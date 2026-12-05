"""
验证容器启动控制脚本的可信选择、更新事务、恢复和代理边界。
"""

import os
import shlex
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Optional

import pytest

ROOT = Path(__file__).resolve().parents[3]
LAUNCHER = ROOT / "docker" / "launcher.sh"
UPDATER = ROOT / "docker" / "update.sh"
UPDATE_WORKER = ROOT / "docker" / "update-worker.sh"
BASE_CONTROL_FILES = ("entrypoint.sh", "update.sh", "browser.sh", "cert.sh")


def _write_bundle(path: Path, label: str, *, extra_files: tuple[str, ...] = ()) -> None:
    """
    创建只用于启动器路由测试的最小控制脚本包，以入口输出区分代际。
    """
    path.mkdir(parents=True)
    for name in BASE_CONTROL_FILES:
        body = "#!/bin/bash\n:\n"
        if name == "entrypoint.sh":
            body = f"#!/bin/bash\nprintf '%s\\n' '{label}'\n"
        (path / name).write_text(body, encoding="utf-8")
    for name in extra_files:
        (path / name).write_text("#!/bin/bash\n:\n", encoding="utf-8")


def test_dockerfile_control_bundle_build_checks_fail_closed() -> None:
    """
    镜像构建必须校验全部控制脚本，任一检查失败都应中止构建。
    """
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")

    assert "FROM ghcr.io/astral-sh/uv:latest AS uv" in dockerfile
    assert "COPY --from=uv /uv /usr/local/bin/uv" in dockerfile
    assert "COPY pyproject.toml uv.lock ./" in dockerfile
    assert "python3 -m venv --without-pip ${VENV_PATH}" in dockerfile
    assert 'sysconfig.get_path("purelib")' in dockerfile
    assert "UV_PROJECT_ENVIRONMENT=${VENV_PATH} uv sync" in dockerfile
    assert "PYTHON_THREAD_INHERIT_CONTEXT=0" in dockerfile
    for option in ("--locked", "--no-default-groups", "--group", "--no-install-project"):
        assert option in dockerfile
    assert "uv-pip-compat" not in dockerfile
    assert "requirements.in" not in dockerfile
    assert "${VENV_PATH}/bin/pip" not in dockerfile
    assert "FROM prepare_payload AS prepare_control" in dockerfile
    assert (
        "-exec cp -f -t /bundle/rootfs/usr/local/lib/moviepilot/control {} +"
        in dockerfile
    )
    assert "bash -n /bundle/rootfs/entrypoint.sh" in dockerfile
    assert (
        "COPY --link --from=prepare_control /bundle/rootfs/ /" in dockerfile
    )
    assert 'ENTRYPOINT [ "/usr/bin/tini", "-g", "--", "/entrypoint.sh" ]' in dockerfile
    assert "CMD /usr/bin/curl -fsS" in dockerfile
    assert '"http://127.0.0.1:${PORT:-3001}/health/ready"' in dockerfile
    assert "system/global?token=moviepilot" not in dockerfile
    assert (
        "for control_script in "
        '/bundle/rootfs/usr/local/lib/moviepilot/control/*.sh; do '
        'bash -n "${control_script}" || exit 1; done'
        in dockerfile
    )


def test_update_sync_selects_target_interpreter_runtime_group(tmp_path: Path) -> None:
    """
    依赖同步根据目标解释器选择自由线程运行依赖组。
    """
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        """
[project]
name = "moviepilot"
version = "0"

[dependency-groups]
runtime-standard = ["standard"]
runtime-free-threaded = ["free-threaded"]
""",
        encoding="utf-8",
    )
    (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    runtime_selector = (
        project / "app" / "runtime" / "dependencies" / "profile.py"
    )
    runtime_selector.parent.mkdir(parents=True)
    runtime_selector.write_text("print('runtime-free-threaded')\n", encoding="utf-8")
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    python_bin = venv_bin / "python3"
    python_bin.write_text(
        "#!/bin/bash\ncat >/dev/null\nprintf '%s\\n' runtime-free-threaded\n",
        encoding="utf-8",
    )
    python_bin.chmod(0o755)
    uv_bin = tmp_path / "uv"
    uv_log = tmp_path / "uv.log"
    uv_bin.write_text(
        f"#!/bin/bash\nprintf '%s\\n' \"$*\" > {shlex.quote(str(uv_log))}\n",
        encoding="utf-8",
    )
    uv_bin.chmod(0o755)
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        VENV_PATH="$2"
        UV_BIN="$3"
        source {UPDATER!s}
        PACKAGE_ENV=()
        UV_OPTIONS=()
        sync_project_dependencies_for "$4"
        """
    )

    subprocess.run(
        [
            "bash",
            "-c",
            script,
            "runtime-profile-test",
            str(tmp_path / "config"),
            str(tmp_path / "venv"),
            str(uv_bin),
            str(project),
        ],
        check=True,
    )

    command = uv_log.read_text(encoding="utf-8")
    assert "--no-default-groups --group runtime-free-threaded" in command


def test_build_profiles_use_full_runtime_capability_probe() -> None:
    """
    两套依赖 profile 必须经过统一的完整运行能力验证。
    """
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")

    assert dockerfile.count(
        'RUN "${VENV_PATH}/bin/python" /tmp/moviepilot-runtime-dependencies.py --full'
    ) == 2
    assert "moviepilot_rust.jieba_cut" not in dockerfile
    assert "moviepilot_rust.zhconv_fast" not in dockerfile


def _run_launcher(
    tmp_path: Path,
    source: Path,
    image: Path,
    *,
    trust_source: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """
    在独立配置目录运行启动器，按需信任临时脚本包以测试代际选择。
    """
    case_env = {
        **os.environ,
        "MOVIEPILOT_SOURCE_CONTROL_DIR": str(source),
        "MOVIEPILOT_IMAGE_CONTROL_DIR": str(image),
        "MOVIEPILOT_RUNTIME_CONTROL_ROOT": str(tmp_path / "run"),
    }
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        case_env.pop(name, None)
    if extra_env:
        case_env.update(extra_env)

    command = ["/bin/bash", str(LAUNCHER)]
    if trust_source:
        command = [
            "/bin/bash",
            "-c",
            'source "$1"; source_bundle_is_trusted() { control_bundle_generation "$1" >/dev/null; }; launcher_main',
            "bootstrap-test",
            str(LAUNCHER),
        ]

    return subprocess.run(
        command,
        env=case_env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_launcher_prefers_complete_trusted_source_bundle(tmp_path: Path) -> None:
    """
    启动器优先使用完整且可信的源码控制脚本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode == 0
    assert result.stdout == "source\n"


@pytest.mark.parametrize("missing_file", BASE_CONTROL_FILES)
def test_launcher_falls_back_when_source_bundle_is_incomplete(
    tmp_path: Path, missing_file: str
) -> None:
    """
    源码控制脚本不完整时回退到镜像内置版本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    (source / missing_file).unlink()

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode == 0
    assert result.stdout == "image\n"


def test_launcher_falls_back_when_source_bundle_has_invalid_shell(tmp_path: Path) -> None:
    """
    源码控制脚本语法无效时回退到镜像内置版本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    (source / "future.sh").write_text("if then\n", encoding="utf-8")

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode == 0
    assert result.stdout == "image\n"


def test_launcher_falls_back_when_source_permissions_are_untrusted(tmp_path: Path) -> None:
    """
    源码控制脚本权限不可信时回退到镜像内置版本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")

    result = _run_launcher(tmp_path, source, image, trust_source=False)

    assert result.returncode == 0
    assert result.stdout == "image\n"


def test_launcher_rejects_invalid_source_and_image_bundles(tmp_path: Path) -> None:
    """
    源码与镜像控制脚本均无效时，启动器拒绝启动。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    (source / "entrypoint.sh").write_text("if then\n", encoding="utf-8")
    (image / "entrypoint.sh").write_text("if then\n", encoding="utf-8")

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode != 0
    assert result.stdout == ""


def test_direct_fallback_never_bypasses_invalid_image_bundle(tmp_path: Path) -> None:
    """
    直接回退路径也必须拒绝无效的镜像控制脚本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    marker = tmp_path / "image-entrypoint-started"
    _write_bundle(source, "source")
    _write_bundle(image, "unused")
    (source / "future.sh").write_text("if then\n", encoding="utf-8")
    (image / "browser.sh").write_text("if then\n", encoding="utf-8")
    (image / "entrypoint.sh").write_text(
        f"#!/bin/bash\ntouch {marker!s}\n",
        encoding="utf-8",
    )

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode != 0
    assert not marker.exists()


def test_launcher_path_cannot_be_hijacked_by_writable_venv(tmp_path: Path) -> None:
    """
    可写虚拟环境中的同名工具不能劫持启动器校验流程。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    fake_bin = tmp_path / "venv-bin"
    marker = tmp_path / "hijacked"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    fake_bin.mkdir()
    fake_stat = fake_bin / "stat"
    fake_stat.write_text(
        f"#!/bin/bash\ntouch {marker!s}\nprintf '0\\n'\n",
        encoding="utf-8",
    )
    fake_stat.chmod(0o755)

    result = _run_launcher(
        tmp_path,
        source,
        image,
        trust_source=False,
        extra_env={"PATH": f"{fake_bin}:{os.environ['PATH']}"},
    )

    assert result.returncode == 0
    assert result.stdout == "image\n"
    assert not marker.exists()


def test_launcher_preserves_inherited_path_and_system_tools_for_entrypoint(
    tmp_path: Path,
) -> None:
    """
    入口脚本继承原 PATH，并补齐标准系统工具目录。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    inherited_path = "/custom/bin:/usr/local/bin:/usr/bin:/bin"
    _write_bundle(source, "unused")
    _write_bundle(image, "image")
    (source / "entrypoint.sh").write_text(
        "#!/bin/bash\ndate +%s >/dev/null\nprintf '%s\\n' \"${PATH}\"\n",
        encoding="utf-8",
    )

    result = _run_launcher(
        tmp_path,
        source,
        image,
        extra_env={"PATH": inherited_path},
    )

    assert result.returncode == 0
    assert result.stdout == (
        f"{inherited_path}:/usr/local/sbin:/usr/local/bin:"
        "/usr/sbin:/usr/bin:/sbin:/bin\n"
    )


def test_launcher_invalid_inherited_path_does_not_block_entrypoint(tmp_path: Path) -> None:
    """
    继承的 PATH 无效时仍可通过系统工具启动入口脚本。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "unused")
    _write_bundle(image, "image")
    (source / "entrypoint.sh").write_text(
        "#!/bin/bash\ndate +%s >/dev/null\nprintf 'started\\n'\n",
        encoding="utf-8",
    )

    result = _run_launcher(
        tmp_path,
        source,
        image,
        extra_env={"PATH": "/definitely-invalid"},
    )

    assert result.returncode == 0
    assert result.stdout == "started\n"


def test_required_control_script_symlink_forces_bundle_fallback(tmp_path: Path) -> None:
    """
    必要控制脚本是符号链接时拒绝源码脚本集并回退。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source", extra_files=("future.sh",))
    _write_bundle(image, "image")
    (source / "update.sh").unlink()
    (source / "update.sh").symlink_to(source / "future.sh")

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode == 0
    assert result.stdout == "image\n"


def test_future_control_script_symlink_forces_bundle_fallback(tmp_path: Path) -> None:
    """
    新增控制脚本是符号链接时同样拒绝源码脚本集并回退。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    (source / "future.sh").symlink_to(source / "browser.sh")

    result = _run_launcher(tmp_path, source, image)

    assert result.returncode == 0
    assert result.stdout == "image\n"


def test_materialized_bundle_must_match_selected_generation(tmp_path: Path) -> None:
    """
    物化后的脚本集必须匹配已选代次，否则停止执行。
    """
    source = tmp_path / "source"
    _write_bundle(source, "source")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        RUNTIME_ROOT="$2"
        materialize_control_bundle "$1" mismatched-generation
        """
    )

    result = subprocess.run(
        ["bash", "-c", script, "bootstrap-test", str(source), str(tmp_path / "run")],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert not (tmp_path / "run" / "mismatched-generation").exists()


def test_launcher_operational_failure_runs_image_entrypoint_directly(tmp_path: Path) -> None:
    """
    启动器运行操作失败时，可直接使用已校验的镜像入口。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "source")
    _write_bundle(image, "image")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        SOURCE_CONTROL_DIR="$1"
        IMAGE_CONTROL_DIR="$2"
        RUNTIME_ROOT="$3"
        source_bundle_is_trusted() {{ control_bundle_generation "$1" >/dev/null; }}
        materialize_control_bundle() {{ return 1; }}
        launch_with_fallback
        """
    )

    result = subprocess.run(
        ["bash", "-c", script, "bootstrap-test", str(source), str(image), str(tmp_path / "run")],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout == "image\n"
    assert "直接使用镜像内置版本启动" in result.stderr


def test_control_generation_automatically_covers_future_shell_files(tmp_path: Path) -> None:
    """
    新增控制脚本自动计入代次摘要，避免遗漏未来文件。
    """
    source = tmp_path / "source"
    _write_bundle(source, "source")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        control_bundle_generation "$1"
        """
    )
    before = subprocess.run(
        ["bash", "-c", script, "bootstrap-test", str(source)],
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    (source / "future.sh").write_text("#!/bin/bash\n:\n", encoding="utf-8")
    after = subprocess.run(
        ["bash", "-c", script, "bootstrap-test", str(source)],
        text=True,
        capture_output=True,
        check=True,
    ).stdout

    assert before != after


def test_control_generation_does_not_depend_on_bundle_directory(tmp_path: Path) -> None:
    """
    内容相同的脚本集在不同目录下生成相同代次。
    """
    first = tmp_path / "first"
    second = tmp_path / "second"
    _write_bundle(first, "same")
    _write_bundle(second, "same")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        control_bundle_generation "$1"
        """
    )

    generations = [
        subprocess.run(
            ["bash", "-c", script, "bootstrap-test", str(bundle)],
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        for bundle in (first, second)
    ]

    assert generations[0] == generations[1]


@pytest.mark.parametrize(
    "fake_sha256sum",
    ("sha256sum() { return 1; }", "sha256sum() { printf '\\n'; return 0; }"),
)
def test_control_generation_rejects_hash_failures(
    tmp_path: Path, fake_sha256sum: str
) -> None:
    """
    哈希工具失败时拒绝输出有效代次。
    """
    source = tmp_path / "source"
    _write_bundle(source, "source")
    script = textwrap.dedent(
        f"""\
        source {LAUNCHER!s}
        {fake_sha256sum}
        control_bundle_generation "$1"
        """
    )

    result = subprocess.run(
        ["bash", "-c", script, "generation-hash-test", str(source)],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert result.stdout == ""


def test_launcher_does_not_promote_proxy_host_to_process_proxy_env(tmp_path: Path) -> None:
    """
    业务代理地址不得自动变成启动进程的全局代理环境。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "unused")
    _write_bundle(image, "image")
    (source / "entrypoint.sh").write_text(
        "#!/bin/bash\nprintf '%s|%s|%s|%s\\n' \"${HTTP_PROXY-unset}\" \"${HTTPS_PROXY-unset}\" \"${http_proxy-unset}\" \"${https_proxy-unset}\"\n",
        encoding="utf-8",
    )

    result = _run_launcher(
        tmp_path,
        source,
        image,
        extra_env={"PROXY_HOST": "http://package-proxy.example:7890"},
    )

    assert result.returncode == 0
    assert result.stdout == "unset|unset|unset|unset\n"


def test_launcher_preserves_explicit_standard_proxy_env(tmp_path: Path) -> None:
    """
    启动器保留用户显式设置的标准代理环境变量。
    """
    source = tmp_path / "source"
    image = tmp_path / "image"
    _write_bundle(source, "unused")
    _write_bundle(image, "image")
    (source / "entrypoint.sh").write_text(
        "#!/bin/bash\nprintf '%s|%s\\n' \"${HTTP_PROXY-unset}\" \"${HTTPS_PROXY-unset}\"\n",
        encoding="utf-8",
    )

    result = _run_launcher(
        tmp_path,
        source,
        image,
        extra_env={
            "HTTP_PROXY": "http://explicit-http.example:8080",
            "HTTPS_PROXY": "http://explicit-https.example:8443",
        },
    )

    assert result.returncode == 0
    assert result.stdout == "http://explicit-http.example:8080|http://explicit-https.example:8443\n"


def test_updater_package_proxy_stays_command_scoped(tmp_path: Path) -> None:
    """
    包下载代理只注入包管理命令，不污染外围进程环境。
    """
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        PROXY_HOST=http://package-proxy.example:7890
        source {UPDATER!s}
        set_package_proxy_env
        printf '%s|%s|%s|%s\\n' "${{HTTP_PROXY-unset}}" "${{HTTPS_PROXY-unset}}" "${{http_proxy-unset}}" "${{https_proxy-unset}}"
        printf '%s\\n' "${{PACKAGE_ENV[*]}}"
        """
    )
    env = dict(os.environ)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env.pop(name, None)

    result = subprocess.run(
        ["bash", "-c", script, "updater-proxy-test", str(tmp_path / "config")],
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout.splitlines() == [
        "unset|unset|unset|unset",
        "HTTP_PROXY=http://package-proxy.example:7890 HTTPS_PROXY=http://package-proxy.example:7890 http_proxy=http://package-proxy.example:7890 https_proxy=http://package-proxy.example:7890",
    ]


def test_updater_has_no_program_update_entrypoints() -> None:
    """
    update.sh 只保留依赖自愈辅助函数，不再下载、替换或恢复主程序与前端。
    """
    updater = UPDATER.read_text(encoding="utf-8")
    for retired_function in (
        "run_moviepilot_update",
        "recover_pending_update",
        "install_backend_and_download_resources",
        "stage_runtime_payload",
        "swap_staged_payload",
        "finalize_update_transaction",
        "rollback_update_transaction",
        "download_and_unzip",
        "check_system_baseline",
    ):
        assert f"function {retired_function}()" not in updater
    for retired_text in (
        "MOVIEPILOT_AUTO_UPDATE",
        "MOVIEPILOT_UPDATE_DEV",
        "github.com/jxxghp/MoviePilot/archive",
        "MoviePilot-Frontend/releases",
        "__update_pending__",
    ):
        assert retired_text not in updater


def test_entrypoint_does_not_keep_retired_package_command_wrapper() -> None:
    """
    依赖恢复统一走 updater 的受控路由后，不再保留旧代理包装器。
    """
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")

    assert "function run_package_command()" not in entrypoint


def test_entrypoint_delegates_restart_to_external_supervisor() -> None:
    """
    容器入口使用内部 supervisor 托管前后端且不包含 Docker 控制面。
    """
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    supervisor = (ROOT / "docker" / "supervisord.conf").read_text(encoding="utf-8")

    assert "docker_http_proxy" not in entrypoint
    assert "/var/run/docker.sock" not in entrypoint
    assert "docker_http_proxy" not in dockerfile
    assert "/usr/bin/supervisord -n -c /etc/supervisor/supervisord.conf" in entrypoint
    assert "run_pending_dev_update_after_supervisor_shutdown" not in entrypoint
    assert "apply_pending_resource_update_at_startup" in entrypoint
    assert "-m app.cli apply-resource-update" in entrypoint
    assert "supervisor_exit_code=$?" in entrypoint
    assert "supervisor" in dockerfile
    assert "[program:moviepilot-nginx]" in supervisor
    assert "[program:moviepilot-backend]" in supervisor
    assert "[program:moviepilot-update-worker]" in supervisor
    assert "user=root" in supervisor
    assert "-name '*.sh' ! -name 'launcher.sh'" in dockerfile
    assert supervisor.count("autorestart=true") == 2


def _wait_for_supervisor_file(process: subprocess.Popen[str], path: Path) -> None:
    """
    等待子进程发布时序屏障，并及时报告入口提前退出。

    :param process: 必须保持存活直到收尾完成的入口进程
    :param path: 由 supervisor 子进程创建的屏障文件
    """
    deadline = time.monotonic() + 10
    while not path.exists():
        assert process.poll() is None, f"入口提前退出：{process.returncode}，尚未生成 {path.name}"
        assert time.monotonic() < deadline, f"等待 supervisor 屏障超时：{path.name}"
        time.sleep(0.01)


@contextmanager
def _running_supervisor_entrypoint(
    tmp_path: Path, exit_code: int
) -> Iterator[subprocess.Popen[str]]:
    """
    在独立进程组执行真实入口控制循环，用文件屏障控制 supervisor 的退出。

    只替换 supervisor 可执行文件、日志和更新副作用，不运行容器初始化。
    失败时回收整组测试进程，避免被入口遗弃的子进程污染后续用例。

    :param tmp_path: 本次用例独占的脚本、更新标记和屏障目录
    :param exit_code: supervisor 在屏障放行后返回的真实退出码
    :yields: 已启动且能接收停止信号的容器入口进程
    """
    supervisor = tmp_path / "supervisor.py"
    supervisor.write_text(
        textwrap.dedent(
            """\
            import itertools
            import os
            import signal
            import sys
            import time
            from pathlib import Path

            root = Path(sys.argv[1])
            signals = itertools.count(1)
            # 每次停止信号均发布独立屏障，退出仍由用例显式放行。
            signal.signal(
                signal.SIGTERM,
                lambda *_: (root / f"signal-{next(signals)}").touch(),
            )
            (root / "supervisor.pid").write_text(str(os.getpid()), encoding="utf-8")
            while not (root / "release").exists():
                time.sleep(0.01)
            (root / "shutdown-completed").touch()
            sys.exit(int(sys.argv[2]))
            """
        ),
        encoding="utf-8",
    )
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    marker = 'SUPERVISOR_SIGNAL_RECEIVED="false"'
    assert entrypoint.count(marker) == 1
    supervisor_loop = marker + entrypoint.split(marker, 1)[1]
    supervisor_loop = supervisor_loop.replace(
        "/usr/bin/supervisord",
        f"{shlex.quote(sys.executable)} {shlex.quote(str(supervisor))} "
        f"{shlex.quote(str(tmp_path))} {exit_code}",
        1,
    )
    script = textwrap.dedent(
        """\
        # 日志替身不调用任何容器服务。
        INFO() { :; }
        WARN() { :; }
        ERROR() { echo "$*" >&2; }
        # 入口重入只留下标记，不启动另一轮容器初始化。
        reexec_entrypoint() { touch "${SUPERVISOR_CASE_DIR}/reexec"; exit 0; }
        """
    ) + supervisor_loop
    process = subprocess.Popen(
        ["bash", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "SUPERVISOR_CASE_DIR": str(tmp_path),
            "SUPERVISOR_RESTART_REQUEST_FILE": str(tmp_path / "restart-request"),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        _wait_for_supervisor_file(process, tmp_path / "supervisor.pid")
        yield process
    finally:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=10)


@pytest.mark.parametrize("exit_code", (0, 23))
@pytest.mark.parametrize("update", (None, "restart-request"))
@pytest.mark.parametrize(
    "signals",
    ((signal.SIGTERM,), (signal.SIGINT,), (signal.SIGTERM, signal.SIGINT, signal.SIGTERM)),
    ids=("term", "int", "repeated"),
)
def test_entrypoint_waits_for_supervisor_shutdown(
    tmp_path: Path, signals: tuple[int, ...], update: Optional[str], exit_code: int
) -> None:
    """
    停止信号不能跳过 supervisor 收尾、篡改退出码或消费待更新标记。
    """
    if update:
        (tmp_path / update).touch()
    with _running_supervisor_entrypoint(tmp_path, exit_code) as process:
        for index, stop_signal in enumerate(signals, start=1):
            process.send_signal(stop_signal)
            _wait_for_supervisor_file(process, tmp_path / f"signal-{index}")
            with pytest.raises(subprocess.TimeoutExpired):
                process.wait(timeout=0.1)
            assert not (tmp_path / "shutdown-completed").exists()

        (tmp_path / "release").touch()
        _, stderr = process.communicate(timeout=10)

        assert process.returncode == exit_code, stderr
        assert (tmp_path / "shutdown-completed").exists()
        assert not (tmp_path / "reexec").exists()
        if update:
            assert (tmp_path / update).exists()


@pytest.mark.parametrize(
    ("exit_code", "update", "reexec"),
    (
        (0, None, False),
        (23, None, False),
        (143, None, False),
        (0, "restart-request", True),
        (23, "restart-request", False),
    ),
)
def test_entrypoint_preserves_supervisor_exit_and_update_restart(
    tmp_path: Path, exit_code: int, update: Optional[str], reexec: bool
) -> None:
    """
    supervisor 自行退出后保留真实状态，且只有成功更新才消费标记并重入。
    """
    if update:
        (tmp_path / update).touch()
    with _running_supervisor_entrypoint(tmp_path, exit_code) as process:
        (tmp_path / "release").touch()
        _, stderr = process.communicate(timeout=10)

        assert process.returncode == exit_code, stderr
        assert (tmp_path / "shutdown-completed").exists()
        assert (tmp_path / "reexec").exists() == reexec
        if update:
            assert (tmp_path / update).exists() != reexec


def test_entrypoint_exits_when_supervisor_is_killed(tmp_path: Path) -> None:
    """
    supervisor 被强制终止后，入口仍须退出而不能无限重试 wait。
    """
    with _running_supervisor_entrypoint(tmp_path, 0) as process:
        supervisor_pid = int((tmp_path / "supervisor.pid").read_text(encoding="utf-8"))
        os.kill(supervisor_pid, signal.SIGKILL)
        _, stderr = process.communicate(timeout=10)

        assert process.returncode == 128 + signal.SIGKILL, stderr
        assert not (tmp_path / "shutdown-completed").exists()
        assert not (tmp_path / "reexec").exists()


def test_resource_update_worker_applies_before_supervisor_shutdown() -> None:
    """
    站点资源 worker 必须先调用后端安装器，再关闭 supervisor 触发入口重载。
    """
    worker = (ROOT / "docker" / "update-worker.sh").read_text(encoding="utf-8")

    assert "temp/site-resource-update/install.json" in worker
    assert "-m app.cli apply-resource-update" in worker
    assert "supervisorctl -c \"${SUPERVISOR_CONFIG}\" shutdown" in worker
    assert worker.index("apply-resource-update") < worker.index("shutdown")


def test_resource_update_worker_skips_without_install_manifest(tmp_path: Path) -> None:
    """
    普通 supervisor 重启误启动 worker 时，无安装清单应安全跳过。
    """
    python_bin = tmp_path / "venv" / "bin" / "python3"
    python_bin.parent.mkdir(parents=True)
    python_bin.write_text("#!/bin/bash\nexit 99\n", encoding="utf-8")
    python_bin.chmod(0o755)

    script = textwrap.dedent(
        f"""\
        CONFIG_DIR={shlex.quote(str(tmp_path / "config"))}
        VENV_PATH={shlex.quote(str(tmp_path / "venv"))}
        source {shlex.quote(str(UPDATE_WORKER))}
        """
    )

    result = subprocess.run(
        ["bash", "-c", script, "update-worker-noop"],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert "未检测到待安装的站点资源清单" in result.stdout


def test_update_reexec_uses_stable_working_directory() -> None:
    """
    更新替换 /app 后，入口重入和 worker 控制面调用必须离开旧工作目录。
    """
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    worker = (ROOT / "docker" / "update-worker.sh").read_text(encoding="utf-8")

    reexec = entrypoint.split("function reexec_entrypoint()", 1)[1].split("}", 1)[0]
    assert reexec.index("cd / || exit 1") < reexec.index("exec /entrypoint.sh")
    assert entrypoint.count("exec /entrypoint.sh") == 1
    assert "--post-update-reexec" not in entrypoint
    assert entrypoint.count("reexec_entrypoint") == 2

    supervisor_start = entrypoint.index("/usr/bin/supervisord -n")
    assert entrypoint.rfind("cd / || exit 1", 0, supervisor_start) > entrypoint.rfind(
        "cd /app || exit", 0, supervisor_start
    )
    worker_stable_cwd = worker.index("cd /", worker.index("apply-resource-update"))
    assert worker_stable_cwd < worker.index("supervisorctl")


def test_staged_resource_download_rejects_empty_response_and_keeps_fallback(
    tmp_path: Path,
) -> None:
    """
    暂存资源下载为空时拒绝新内容，保留旧资源回退。
    """
    destination = tmp_path / "stage" / "sites.bin"
    fallback = tmp_path / "live" / "sites.bin"
    destination.parent.mkdir()
    fallback.parent.mkdir()
    fallback.write_text("old-resource\n", encoding="utf-8")
    script = textwrap.dedent(
        f"""\
        source {UPDATER!s}
        INFO() {{ :; }}
        WARN() {{ :; }}
        ERROR() {{ :; }}
        curl() {{ return 0; }}
        download_staged_resource https://resources.example/sites.bin \\
            "$1" "$2" sites.bin
        cat "$1"
        """
    )
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            script,
            "resource-download-test",
            str(destination),
            str(fallback),
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == "old-resource\n"


def test_package_index_probe_is_cacheless_and_bounded(tmp_path: Path) -> None:
    """
    包索引探测禁用缓存和重试，限制超时并清理临时目录。
    """
    timeout_log = tmp_path / "timeout.log"
    script = textwrap.dedent(
        f"""\
        CONFIG_DIR="$1"
        VENV_PATH="$2"
        TIMEOUT_LOG="$3"
        UV_BIN="$4"
        PIP_PROXY=https://packages.example/simple
        PROXY_HOST=
        source {UPDATER!s}
        timeout() {{ printf '%s\n' "$*" > "${{TIMEOUT_LOG}}"; return 124; }}
        test_connectivity_package 0 || true
        """
    )

    subprocess.run(
        [
            "bash",
            "-c",
            script,
            "package-probe-test",
            str(tmp_path / "config"),
            str(tmp_path / "venv"),
            str(timeout_log),
            "/fake/uv",
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    command = timeout_log.read_text(encoding="utf-8")
    assert command.startswith("--kill-after=2s 10s env ")
    assert "UV_NO_CACHE=1" in command
    assert "UV_HTTP_TIMEOUT=5" in command
    assert "UV_HTTP_RETRIES=0" in command
    assert "/fake/uv pip install --target " in command
    assert (
        " --no-deps --default-index https://packages.example/simple pip-hello-world" in command
    )
    assert "uninstall" not in command
    probe_dir = Path(command.split("--target ", 1)[1].split(" ", 1)[0])
    assert not probe_dir.exists()
