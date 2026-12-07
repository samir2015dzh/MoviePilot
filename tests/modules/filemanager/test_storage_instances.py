"""
验证文件管理模块按精确实例身份路由存储实现，并遵守冻结的提供方类型。
"""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.application.storage import StorageHelper, StorageModuleCallPolicy
from app.foundation.singleton import Singleton
from app.modules.filemanager.module import FileManagerModule
from app.schemas.file import FileItem
from app.schemas.system import StorageConf


@pytest.fixture
def configurations(monkeypatch):
    """
    注入可变的纯内存配置和精确身份解析，不读取真实账号。
    """
    values = []

    def get_storage(_self, reference):
        """
        复现精确 ID 优先、类型别名选择第一项的配置合同。
        """
        return next((item for item in values if item.id == reference), next(
            (item for item in values if item.type == reference), None,
        ))

    monkeypatch.setattr(StorageHelper, "get_storagies", staticmethod(lambda: values))
    monkeypatch.setattr(StorageHelper, "get_storage", get_storage)

    def set_storage(helper, reference, conf):
        """
        只更新明确选择的账号配置，禁止测试意外创建未知账号。
        """
        target = get_storage(helper, reference)
        assert target is not None
        target.config = deepcopy(conf)

    monkeypatch.setattr(StorageHelper, "set_storage", set_storage)
    monkeypatch.setattr(StorageHelper, "reset_storage", lambda helper, reference: set_storage(helper, reference, {}))
    return values


def test_module_routes_exact_identity(configurations, monkeypatch):
    """
    模块按 ID 构造实现，类型别名选择首个实例，未配置的 ID 不构造实现。
    """
    configurations.extend([
        StorageConf(id=f"storage-route-{suffix}", type="nas") for suffix in ("a", "b")
    ])

    class Provider(metaclass=Singleton):
        """
        不创建实际连接的参数化存储实现。
        """

        schema = SimpleNamespace(value="nas")

        def __init__(self, storage_id=None):
            """
            记录宿主选择的身份。
            """
            self.storage_id = storage_id

    monkeypatch.setattr(Provider, "_instances", {}, raising=False)
    module = object.__new__(FileManagerModule)
    module._storage_schemas = [Provider]
    select = module._FileManagerModule__get_storage_oper
    first, second = select("storage-route-a"), select("storage-route-b")
    assert first.storage_id == "storage-route-a"
    assert second.storage_id == "storage-route-b"
    assert select("storage-not-configured") is None
    assert select("nas") is first


@pytest.mark.parametrize("mutation", ["delete", "retype"])
def test_host_factory_rejects_invalid_frozen_identity(configurations, mutation):
    """
    宿主工厂也遵守冻结类型，删除或换型后不得构造原账号或兄弟账号客户端。
    """
    configurations.extend([StorageConf(id="nas-home", type="nas"), StorageConf(id="nas-backup", type="nas")])
    provider = Mock(schema=SimpleNamespace(value="nas"))
    module = object.__new__(FileManagerModule)
    module._storage_schemas = [provider]
    module._support_storages = ["nas"]
    with StorageModuleCallPolicy("nas").reference_scope():
        if mutation == "delete":
            configurations.pop(0)
        else:
            configurations[0] = StorageConf(id="nas-home", type="other")
        assert module._supports_storage("nas") is False
        assert module._FileManagerModule__get_storage_oper("nas") is None
        assert module._FileManagerModule__get_storage_oper("nas-home") is None
        provider.assert_not_called()
        assert module._FileManagerModule__get_storage_oper("nas-backup") is provider.return_value
        provider.assert_called_once_with("nas-backup")


@pytest.mark.parametrize("method,argument_kind", [
    ("list_files", "item"), ("any_files", "item"), ("create_folder", "name"),
    ("get_folder", "storage"), ("download_file", "item"), ("upload_file", "path"),
    ("link_file", "path"), ("delete_file", "item"), ("rename_file", "name"),
    ("get_file_item", "storage"), ("get_file_item_strict", "storage"),
    ("get_parent_item", "item"), ("snapshot_storage", "storage"),
])
def test_all_module_capability_guards_accept_instance_ids(configurations, monkeypatch, method, argument_kind):
    """
    覆盖所有文件能力入口，防止精确路由之前仍按类型白名单拒绝实例 ID。
    """
    configurations.append(StorageConf(id="storage-guard-b", type="nas"))
    module = object.__new__(FileManagerModule)
    module._support_storages = ["nas"]
    item = FileItem(storage="storage-guard-b", path="/films/", type="dir")
    operator = Mock()
    operator.list.return_value = []
    operator.get_item_strict.return_value = item
    select = Mock(return_value=operator)
    monkeypatch.setattr(module, "_FileManagerModule__get_storage_oper", select)
    args = {
        "item": (item,), "name": (item, "new-name"), "path": (item, Path("/target")),
        "storage": (item.storage, Path("/films")),
    }[argument_kind]
    getattr(module, method)(*args)
    assert select.call_count == 1
    assert select.call_args.args[0] == "storage-guard-b"
