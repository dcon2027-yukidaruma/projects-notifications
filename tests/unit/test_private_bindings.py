import ast
import hashlib
import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from tests.support import ROOT, fake_bindings, save
import private_bindings as bindings


class PrivateBindings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "bindings.json"
        self.schema = json.loads((ROOT / "runtime/bindings.schema.json").read_text())
        self.values = fake_bindings(self.schema)
        save(self.path, {"version": 1, "replacements": self.values})

    def test_private_typed_inventory_and_no_identity_values(self):
        self.assertEqual(bindings.load(self.path, self.schema), self.values)
        for key in self.values:
            value = dict(self.values)
            value[key] = key
            save(self.path, {"version": 1, "replacements": value})
            with self.assertRaises(bindings.BindingError):
                bindings.load(self.path, self.schema)

    def test_missing_extra_or_malformed_values_rejected(self):
        for change in (
            lambda x: x.pop(next(iter(x))),
            lambda x: x.update(extra="bad"),
            lambda x: x.update({next(iter(x)): "'); __import__('os').system('bad') #"}),
        ):
            value = dict(self.values)
            change(value)
            save(self.path, {"version": 1, "replacements": value})
            with self.assertRaises(bindings.BindingError):
                bindings.load(self.path, self.schema)

    def test_schema_version_and_private_file_size(self):
        save(self.path, {"version": 2, "replacements": self.values})
        with self.assertRaises(bindings.BindingError):
            bindings.load(self.path, self.schema)
        self.path.write_bytes(b"x" * 65537)
        with self.assertRaises(bindings.BindingError):
            bindings.load(self.path, self.schema)

    def test_only_constants_change_and_replacement_is_simultaneous(self):
        tree = bindings.Constants({"AAA": "BBB", "BBB": "CCC"}).visit(
            ast.parse("value = 'AAA BBB'\nnumber = 3")
        )
        namespace = {}
        exec(compile(tree, "fixture", "exec"), namespace)
        self.assertEqual(namespace["value"], "BBB CCC")
        self.assertEqual(namespace["number"], 3)

    def test_hash_pin_is_rechecked_when_module_executes(self):
        code = self.path.with_name("app.py")
        code.write_bytes(b"value='AAA'")
        loader = bindings.Loader(
            code, hashlib.sha256(code.read_bytes()).hexdigest(), {"AAA": "BBB"}
        )
        module = types.ModuleType("fixture")
        loader.exec_module(module)
        self.assertEqual(module.value, "BBB")
        code.write_bytes(b"value='CHANGED'")
        with self.assertRaises(bindings.BindingError):
            loader.exec_module(module)

    def test_all_release_files_validate_and_bound_app_matches_private_ids(self):
        files = bindings.manifests(ROOT)
        self.assertIn((ROOT / "runtime/entrypoint.py").resolve(), files)
        with bindings.application(ROOT, self.path) as app:
            self.assertEqual(app.APPLICATION, self.values["7000000000000000006"])
            import project_bot

            self.assertIn(self.values["example-org"], project_bot.PROJECT_URL)
            import scope_reconcile

            self.assertEqual(scope_reconcile.REPOSITORY, self.values["example-repo"])

    def test_finder_does_not_transform_stdlib_or_unknown_module(self):
        finder = bindings.Finder({}, self.values)
        self.assertIsNone(finder.find_spec("json"))
        self.assertIsNone(finder.find_spec("not_a_real_module"))

    def test_restricted_owner_and_mode(self):
        if os.name != "posix":
            self.skipTest("POSIX ownership")
        self.path.chmod(0o644)
        with self.assertRaises(bindings.BindingError):
            bindings.load(self.path, self.schema)
