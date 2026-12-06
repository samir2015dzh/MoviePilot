"""
下载器既有任务的文件选择与启停状态模拟；不注册测试用例。
"""


def existing_task(_module, server, torrent_hash, names, *, wanted=(), completed=(), stopped=False, tags=(), error=False):
    """
    让真实 qBittorrent 模块把本次添加解释为已有任务，并用可变状态模拟下载器的文件选择、启停与标签。

    文件写入、启动和标签读写都会改变模拟状态，使模块写入后的回读确认能看到真实效果。

    :param _module: 当前的 qBittorrent 下载器模块，保留位置参数与调用方一致
    :param server: 被替换的外部下载器客户端
    :param torrent_hash: 已有任务的哈希
    :param names: 种子内文件的相对路径
    :param wanted: 当前已选中的文件索引
    :param completed: 当前已下载完成的文件索引
    :param stopped: 任务当前是否处于暂停状态
    :param tags: 任务当前的标签
    :param error: 下载器是否报告任务出错（qB missingFiles）
    :return: 文件状态（索引到 wanted/completed）与任务状态（stopped/tags）两个可变字典
    """
    files = {index: {"wanted": index in wanted, "completed": index in completed} for index in range(len(names))}
    task = {"stopped": stopped, "tags": list(tags)}

    def read_files(*_args, **_kwargs):
        """
        按 qBittorrent 文件对象协议投影当前模拟状态。
        """
        return [
            {"id": index, "name": name, "priority": 1 if files[index]["wanted"] else 0,
             "progress": 1 if files[index]["completed"] else 0}
            for index, name in enumerate(names)
        ]

    def write_files(*args, **kwargs):
        """
        记录被设为下载或不下载的文件。
        """
        file_ids = kwargs["file_ids"] if "file_ids" in kwargs else args[1]
        for file_id in file_ids:
            files[file_id]["wanted"] = kwargs.get("priority", 1) > 0
        return True

    def start(*_args, **_kwargs):
        """
        启动任务后状态变为运行。
        """
        task["stopped"] = False
        return True

    def stop(*_args, **_kwargs):
        """
        暂停任务。
        """
        task["stopped"] = True
        return True

    def add_tags(*_args, ids=None, tags=(), **_kwargs):
        """
        qB 追加标签。
        """
        task["tags"] += [tag for tag in tags if tag not in task["tags"]]
        return True

    def remove_tags(*_args, ids=None, tag=(), **_kwargs):
        """
        qB 移除指定标签。
        """
        removed = [tag] if isinstance(tag, str) else list(tag)
        task["tags"] = [item for item in task["tags"] if item not in removed]
        return True

    def read_torrents(*_args, **_kwargs):
        """
        返回带当前启停状态与标签的已有任务。
        """
        state = "missingFiles" if error else "pausedDL" if task["stopped"] else "downloading"
        torrent = {"hash": torrent_hash, "name": "Show", "tags": ",".join(task["tags"]), "state": state}
        return [torrent], False

    server.add_torrent.return_value = (False, [])
    server.add_torrent_with_status.return_value = (None, False)
    server.get_torrents.side_effect = read_torrents
    server.get_files.side_effect = read_files
    server.set_files.side_effect = write_files
    server.start_torrents.side_effect = start
    server.torrents_set_force_start.side_effect = start
    server.resume_torrents.side_effect = start
    server.stop_torrents.side_effect = stop
    server.set_torrents_tag.side_effect = add_tags
    server.remove_torrents_tag.side_effect = remove_tags
    return files, task
