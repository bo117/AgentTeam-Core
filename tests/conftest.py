import os
import tempfile


_storage = tempfile.TemporaryDirectory(prefix="agentteam-upgrade-tests-")
_previous_storage = os.environ.get("WDA_STORAGE_ROOT")
os.environ["WDA_STORAGE_ROOT"] = _storage.name


def pytest_unconfigure(config):
    if _previous_storage is None:
        os.environ.pop("WDA_STORAGE_ROOT", None)
    else:
        os.environ["WDA_STORAGE_ROOT"] = _previous_storage
    _storage.cleanup()
