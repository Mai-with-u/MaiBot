"""挑选插件 Runner 可以继承的环境变量。

用户常把其他程序的密钥放在系统环境变量里，插件进程不需要它们。这里只放行启动 Python、访问网络、
调用浏览器和图形界面所需的变量，其余一律不传；用户可以按名称额外放行。
"""

from typing import Dict, List, Mapping, Tuple

ENV_RUNNER_EXTRA_ENV = "MAIBOT_RUNNER_EXTRA_ENV"
"""用户额外放行给插件的环境变量名，以英文逗号分隔。"""

# 比较时统一大写：Windows 的变量名不分大小写，代理变量在 Linux 上则大小写都有人用
_INHERITED_NAMES = frozenset(
    {
        # 用户、路径与终端
        "HOME",
        "LOGNAME",
        "PATH",
        "PWD",
        "SHELL",
        "TERM",
        "TMPDIR",
        "TZ",
        "USER",
        # 语言
        "LANG",
        "LANGUAGE",
        # Windows 系统目录与进程启动
        "ALLUSERSPROFILE",
        "APPDATA",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432",
        "COMSPEC",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "NUMBER_OF_PROCESSORS",
        "OS",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_IDENTIFIER",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "PUBLIC",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "USERDOMAIN",
        "USERNAME",
        "USERPROFILE",
        "WINDIR",
        # 动态库与虚拟环境
        "CONDA_PREFIX",
        "DYLD_FALLBACK_LIBRARY_PATH",
        "DYLD_LIBRARY_PATH",
        "LD_LIBRARY_PATH",
        "LD_PRELOAD",
        "VIRTUAL_ENV",
        # 代理与证书
        "ALL_PROXY",
        "CURL_CA_BUNDLE",
        "FTP_PROXY",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NODE_EXTRA_CA_CERTS",
        "NO_PROXY",
        "REQUESTS_CA_BUNDLE",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        # 图形界面与浏览器
        "DBUS_SESSION_BUS_ADDRESS",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        # Android（Termux）
        "ANDROID_DATA",
        "ANDROID_ROOT",
        "PREFIX",
        # 显卡与本地模型目录
        "CUDA_VISIBLE_DEVICES",
        "HF_ENDPOINT",
        "HF_HOME",
    }
)
_INHERITED_PREFIXES: Tuple[str, ...] = ("LC_", "MAIBOT_", "PLAYWRIGHT_", "PYTHON", "XDG_")
# 宿主与 Bot 进程之间的维护通道，插件不应直接连接
_HOST_ONLY_NAMES = frozenset({"MAIBOT_HOST_CONTROL_ENDPOINT"})


def select_runner_environment(environ: Mapping[str, str]) -> Tuple[Dict[str, str], List[str]]:
    """从当前进程的环境变量中挑出 Runner 可以继承的部分。

    Args:
        environ: 当前进程的环境变量。

    Returns:
        Tuple[Dict[str, str], List[str]]: 放行的变量，以及未放行的变量名（只有名称，不含值）。
    """
    extra_names = {name.strip().upper() for name in environ.get(ENV_RUNNER_EXTRA_ENV, "").split(",") if name.strip()}
    inherited: Dict[str, str] = {}
    withheld: List[str] = []
    for name, value in environ.items():
        upper_name = name.upper()
        allowed = upper_name in _INHERITED_NAMES or upper_name in extra_names
        if upper_name not in _HOST_ONLY_NAMES and (allowed or upper_name.startswith(_INHERITED_PREFIXES)):
            inherited[name] = value
        else:
            withheld.append(name)
    return inherited, sorted(withheld)
