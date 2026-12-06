"""
插件加载器只处理加载列表中的插件目录，其余目录与缺少入口的目录都被跳过。
"""

from types import SimpleNamespace

from app.runtime.extensions.plugin.loader import PluginLoader


def _recording_logger(messages: list[str]) -> SimpleNamespace:
    """
    记录调试日志，便于确认跳过原因。
    """
    return SimpleNamespace(
        debug=messages.append,
        info=lambda *_args: None,
        warning=lambda *_args: None,
        error=lambda *_args: None,
    )


def test_loader_skips_directories_outside_targets_and_without_entry(tmp_path) -> None:
    """
    未列入加载列表的目录、私有目录、普通文件和缺少 __init__.py 的目录都不会被导入。
    """
    (tmp_path / "otherplugin").mkdir()
    (tmp_path / "otherplugin" / "__init__.py").write_text("raise RuntimeError('不应导入')\n", encoding="utf-8")
    (tmp_path / "_private").mkdir()
    (tmp_path / "readme.txt").write_text("not a plugin\n", encoding="utf-8")
    (tmp_path / "targetplugin").mkdir()
    messages: list[str] = []
    loader = PluginLoader(
        plugins_root=tmp_path,
        import_preparer=lambda **_kwargs: None,
        import_scanner=lambda **_kwargs: None,
        log=_recording_logger(messages),
    )

    plugins = loader.load("TargetPlugin", [], lambda _candidate: True)

    assert plugins == []
    assert "跳过插件目录：otherplugin（不在加载列表中）" in messages
    assert "跳过插件目录：targetplugin（缺少__init__.py）" in messages
    assert not any("_private" in message or "readme" in message for message in messages)


def test_loader_returns_empty_when_nothing_is_installed(tmp_path) -> None:
    """
    没有指定插件且已安装列表为空时，不扫描插件目录。
    """
    messages: list[str] = []
    loader = PluginLoader(
        plugins_root=tmp_path,
        import_preparer=lambda **_kwargs: None,
        import_scanner=lambda **_kwargs: None,
        log=_recording_logger(messages),
    )

    assert loader.load(None, [], lambda _candidate: True) == []
    assert messages == ["没有需要加载的插件"]
