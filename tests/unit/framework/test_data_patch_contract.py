"""Every registered data patch class satisfies the framework's DataPatch contract."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agento.framework.module_validator import validate_module
from agento.framework.setup import CORE_MODULES_DIR

MODULES = Path(CORE_MODULES_DIR)
DECLARED = [
    (d, p)
    for d in sorted(MODULES.iterdir())
    if (d / "data_patch.json").is_file()
    for p in json.loads((d / "data_patch.json").read_text())["patches"]
]


def test_modules_declare_data_patches():
    assert DECLARED  # the shipped classes themselves run in tests/integration/test_setup_upgrade_fresh_db.py (TST-5)


SHIPPED = sorted({d for d, _ in DECLARED})


@pytest.mark.parametrize("module_dir", SHIPPED, ids=[d.name for d in SHIPPED])
def test_shipped_declaration_passes_the_static_validator(module_dir):
    assert not [e for e in validate_module(module_dir) if "data_patch" in e]


def _errors(tmp_path, source):
    mod = tmp_path / "demo"
    (mod / "src").mkdir(parents=True)
    (mod / "module.json").write_text(json.dumps({"name": "demo", "version": "1.0.0", "description": "d"}))
    (mod / "src" / "p.py").write_text(source)
    (mod / "data_patch.json").write_text(json.dumps({"patches": [{"name": "P", "class": "src.p.P"}]}))
    return validate_module(mod)


@pytest.mark.parametrize("source", [
    "class P:\n    def apply(self, conn):\n        pass\n",
    "class P:\n    pass\n",
])
def test_validator_rejects_a_patch_without_require(tmp_path, source):
    assert any("no require() method" in e or "no apply() method" in e for e in _errors(tmp_path, source))


def test_validator_accepts_methods_from_a_base(tmp_path):
    src = ("class B:\n    def apply(self, conn):\n        pass\n    def require(self):\n        return []\n\n\n"
           "class P(B):\n    pass\n")
    assert not any("data_patch.json" in e for e in _errors(tmp_path, src))


def test_validator_reports_malformed_source_as_an_error(tmp_path):
    assert any("cannot be parsed" in e for e in _errors(tmp_path, "class P(:\n"))


def test_validator_never_executes_module_code(tmp_path):
    sentinel = tmp_path / "ran"
    src = f"open({str(sentinel)!r}, 'w').write('x')\n\n\nclass P:\n    def apply(self, conn):\n        pass\n"
    assert any("no require() method" in e for e in _errors(tmp_path, src))
    assert not sentinel.exists()


def test_validator_does_not_fail_on_a_base_it_cannot_see(tmp_path):
    src = "from elsewhere import Base\n\n\nclass P(Base):\n    pass\n"
    assert not any("data_patch.json" in e for e in _errors(tmp_path, src))


def _module(tmp_path, manifest_extra, file_value=None):
    mod = tmp_path / "demo"
    (mod / "src").mkdir(parents=True)
    (mod / "module.json").write_text(json.dumps({"name": "demo", "version": "1.0.0", "description": "d", **manifest_extra}))
    if file_value is not None:
        (mod / "data_patch.json").write_text(json.dumps(file_value))
    return mod


@pytest.mark.parametrize("value", [[1], {"patches": [1]}, {"patches": "x"}, {"patches": [{"name": "P"}]},
                                   {"patches": [{"name": "P", "class": 3}]}])
def test_both_sources_reject_a_malformed_declaration(tmp_path, value):
    from agento.framework.module_loader import patch_declarations

    assert patch_declarations(value)[1]
    for_file = _module(tmp_path / "f", {}, value)
    for_inline = _module(tmp_path / "i", {"data_patches": value})
    assert any("data patch" in e for e in validate_module(for_file))
    assert any("data patch" in e for e in validate_module(for_inline))


def test_the_loader_refuses_a_malformed_declaration():
    from agento.framework.data_patch import get_all_pending
    from agento.framework.module_loader import ModuleManifest

    m = ModuleManifest(name="demo", version="1", description="d", path=Path("/x"), data_patches={"patches": [1]})
    with patch("agento.framework.data_patch.get_all_applied", return_value=set()), \
            pytest.raises(ValueError, match="data patches"):
        get_all_pending([m], conn=None)


def test_validator_reads_a_declared_encoding_and_defers_an_alias(tmp_path):
    mod = tmp_path / "enc"
    (mod / "src").mkdir(parents=True)
    (mod / "module.json").write_text(json.dumps({"name": "enc", "version": "1.0.0", "description": "d"}))
    src = "# -*- coding: latin-1 -*-\n# caf\xe9\nclass P:\n    def apply(self, conn):\n        pass\n    def require(self):\n        return []\n"
    (mod / "src" / "p.py").write_bytes(src.encode("latin-1"))
    (mod / "data_patch.json").write_text(json.dumps({"patches": [{"name": "P", "class": "src.p.P"}]}))
    assert not any("data_patch.json" in e for e in validate_module(mod))


@pytest.mark.parametrize("source", ["from elsewhere import Base\nP = Base\n", "from x import P\n",
                                    "def deco(c):\n    return c\n\n\n@deco\nclass P:\n    pass\n"])
def test_validator_defers_a_binding_it_cannot_resolve(tmp_path, source):
    assert not any("data_patch.json" in e for e in _errors(tmp_path, source))


def test_validator_fails_a_name_bound_nowhere(tmp_path):
    assert any("is not defined" in e for e in _errors(tmp_path, "class Q:\n    pass\n"))


@pytest.mark.parametrize("falsey", [None, [], {}, "", 0])
def test_a_falsey_declaration_is_the_same_in_the_loader_and_the_validator(tmp_path, falsey):
    from agento.framework.module_loader import select_patch_declaration

    assert select_patch_declaration(falsey, None) == {} == select_patch_declaration(None, falsey)
    assert select_patch_declaration(falsey, {"patches": []}) == {"patches": []}
    assert not any("data patch" in e for e in validate_module(_module(tmp_path / "f", {}, falsey)))
    assert not any("data patch" in e for e in validate_module(_module(tmp_path / "i", {"data_patches": falsey})))


@pytest.mark.parametrize("body", [
    "    apply = staticmethod(lambda conn: None)\n    require = apply\n",
    "    def apply(self, conn):\n        pass\n    require: object = lambda self: []\n",
    "    def apply(self, conn):\n        pass\n    if True:\n        def require(self):\n            return []\n",
])
def test_validator_accepts_members_bound_by_assignment_or_a_branch(tmp_path, body):
    assert not any("data_patch.json" in e for e in _errors(tmp_path, "class P:\n" + body))


def test_validator_defers_a_class_with_a_metaclass(tmp_path):
    assert not any("data_patch.json" in e for e in _errors(tmp_path, "class P(metaclass=type):\n    pass\n"))


@pytest.mark.parametrize("source", [
    "class P:\n    from builtins import list as require\n    def apply(self, conn):\n        pass\n",
    "def deco(c):\n    c.require = lambda self: []\n    return c\n\n\n@deco\nclass B:\n    def apply(self, conn):\n        pass\n\n\nclass P(B):\n    pass\n",
])
def test_validator_defers_an_import_in_the_class_body_and_a_decorated_base(tmp_path, source):
    assert not any("data_patch.json" in e for e in _errors(tmp_path, source))


@pytest.mark.parametrize("body", [
    "    def apply(self, conn):\n        pass\n    locals().update(require=lambda self: [])\n",
    "    def apply(self, conn):\n        pass\n    require = staticmethod(lambda: [])\n",
    "    def apply(self, conn, _=locals().update(require=lambda self: [])):\n        pass\n",
    "    def apply(self, conn) -> locals().update(require=lambda self: []):\n        pass\n",
    "    def apply(self, conn):\n        pass\n    @staticmethod\n    def require():\n        return []\n",
    "    def apply(self, conn):\n        pass\n    class require:\n        pass\n",
])
def test_validator_defers_any_class_body_statement_it_cannot_read_plainly(tmp_path, body):
    assert not any("data_patch.json" in e for e in _errors(tmp_path, "class P:\n" + body))


def test_validator_defers_a_class_whose_base_has_a_dunder_hook(tmp_path):
    src = ("class B:\n    def __init_subclass__(cls):\n        cls.require = lambda self: []\n\n\n"
           "class P(B):\n    def apply(self, conn):\n        pass\n")
    assert not any("data_patch.json" in e for e in _errors(tmp_path, src))


def test_validator_defers_a_class_whose_own_dunder_is_harmless(tmp_path):
    assert not any("no require() method" in e for e in _errors(tmp_path, "class P:\n    def __init__(self):\n        pass\n    def apply(self, conn):\n        pass\n"))


@pytest.mark.parametrize("src", [
    "class B:\n    def __init__(self):\n        pass\n\n\nclass P(B):\n    def apply(self, conn):\n        pass\n",
    "class B:\n    def __init__(self):\n        self.__class__.require = lambda self: []\n\n\n"
    "class P(B):\n    def apply(self, conn):\n        pass\n",
])
def test_validator_defers_any_class_with_a_base(tmp_path, src):
    assert not any("data_patch.json" in e for e in _errors(tmp_path, src))


def test_validator_still_fails_a_class_with_no_base_and_no_require(tmp_path):
    assert any("no require() method" in e for e in _errors(tmp_path, "class P:\n    def apply(self, conn):\n        pass\n"))


@pytest.mark.parametrize("src", [
    "class P:\n    def __init__(self):\n        self.__class__.require = lambda self: []\n    def apply(self, conn):\n        pass\n",
    "object = type('B', (), {'require': lambda self: []})\n\n\nclass P(object):\n    def apply(self, conn):\n        pass\n",
])
def test_validator_defers_an_own_dunder_and_a_rebound_object(tmp_path, src):
    assert not any("data_patch.json" in e for e in _errors(tmp_path, src))
