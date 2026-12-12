"""A development build must never touch the regular app's devices."""
import importlib.util
import json
import sys
from pathlib import Path

SRC = Path(__file__).parents[1] / "kasa_mqtt_bridge" / "bridge.py"
sys.path.insert(0, str(SRC.parent))


def load(version, tmp_path):
    text = SRC.read_text()
    import re
    text = re.sub(r'^VERSION = ".*"$', f'VERSION = "{version}"', text, count=1, flags=re.M)
    f = tmp_path / f"bridge_{version.replace('.', '_').replace('-', '_')}.py"
    f.write_text(text)
    spec = importlib.util.spec_from_file_location(f.stem, f)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.STORE = str(tmp_path / "data_devices.json")
    m.LEGACY_STORE = str(tmp_path / "share_devices.json")
    m.MIGRATED = str(tmp_path / "migrated")
    return m


PROD_LIST = [{"key": "kasa_aabbccddeeff", "name": "Heater", "host": "10.0.0.2"}]


def test_release_build_uses_shared_names(tmp_path):
    m = load("2.1.0", tmp_path)
    assert (m.DEV, m.BASE, m.KEY) == (False, "kasa_bridge", "kasa_")


def test_dev_build_has_its_own_topics_and_keys(tmp_path):
    m = load("2.1.0-dev.1", tmp_path)
    assert m.DEV and m.BASE == "kasa_bridge_dev" and m.STATUS == "kasa_bridge_dev/status"
    assert m.KEY == "kasadev_"


def test_dev_build_never_imports_the_regular_list(tmp_path):
    m = load("2.1.0-dev.1", tmp_path)
    Path(m.LEGACY_STORE).write_text(json.dumps(PROD_LIST))
    m.migrate_store()
    assert m.load_store() == []


def test_dev_build_ignores_foreign_devices_already_stored(tmp_path):
    m = load("2.1.0-dev.1", tmp_path)
    mine = {"key": "kasadev_112233445566", "name": "Bulb", "host": "10.0.0.9"}
    Path(m.STORE).write_text(json.dumps(PROD_LIST + [mine]))
    assert m.load_store() == [mine]


def test_release_build_still_migrates(tmp_path):
    m = load("2.1.0", tmp_path)
    Path(m.LEGACY_STORE).write_text(json.dumps(PROD_LIST))
    m.migrate_store()
    assert m.load_store() == PROD_LIST
