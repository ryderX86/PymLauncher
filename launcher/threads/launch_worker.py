"""
minecraftlauncher.back.game_launcher

Builds the launch command for Minecraft, performs argument-template
substitution, and starts the game process.
"""

from collections.abc import Callable
from string import Template
from typing import Any
from xml.etree.ElementTree import Element, XMLPullParser
import logging
import os
import random
import re
import subprocess
import threading

from PySide6.QtCore import QObject, Signal, Slot

from launcher import (
    JarRedownloadBehavior,
    config,
    constants,
    paths,
)
from launcher.auth import LauncherAccount, MinecraftToken
from launcher.back import java_manager, library_manager
from launcher.back.account_manager import account_man
from launcher.back.game_installer import GameInstaller
from launcher.datatypes import LaunchProfile
from launcher.datatypes.game_version import GameVersion, JVMLaunchArg
from launcher.datatypes.java_version.java_version import (
    is_affected_by_jvm2shell,
)
from launcher.functions import is_path_valid, remove_empty_strings

log = logging.getLogger(__name__)

TEMPLATE_LEFTOVERS_REGEX = re.compile(r"${([a-zA-Z0-9_\-]+)}")

MAXIMUM_LOG_LINES = 1024
MAXIMUM_LINE_LENGTH = 65536

LEGACY_LAUNCH_ARGS_DEFAULT = (
    "--username ${auth_player_name} --session ${auth_session} "
    "--versionName ${version_name} "
    "--accessToken ${auth_access_token} --gameDir ${game_directory} "
    "--assetsDir ${assets_root} --userProperties {} "
    "--userType msa"
)

JAVA2SHELL_WORKAROUND = [
    "-XX:+UnlockDiagnosticVMOptions",
    "-XX:-UseBASE64Intrinsics",
]


def _get_session_arg(token: MinecraftToken):
    return f"token:{token.access_token}:{token.uuid}"


def _substitute(template: str, values: dict[str, str]):
    values = {k: v for k, v in values.items() if v is not None}
    t = Template(template)
    subbed = t.safe_substitute(values)
    # unfrozen only so auth tokens don't get leaked into logs when built:
    # startdebug
    if constants.DEV and "${" in subbed:
        leftovers: list[str] = TEMPLATE_LEFTOVERS_REGEX.findall(subbed)
        if "xuid" in leftovers:
            leftovers.remove("xuid")
        if leftovers:
            log.warning(
                "Unsubstituted template leftover(s) in string: '%s'",
                str(leftovers),
            )
    # enddebug
    return subbed


def parse_jre_version_text(txt: str):
    id_line = txt.splitlines()[0]
    quote1_idx = id_line.index('"')
    quote2_idx = id_line.index('"', quote1_idx + 2)
    full_version = id_line[quote1_idx + 1 : quote2_idx]
    if "_" in full_version:
        full_version = full_version[: full_version.index("_")]
    if "+" in full_version:
        full_version = full_version[: full_version.index("+")]
    if "-b" in full_version:
        full_version = full_version[: full_version.index("-b")]
    if len(full_version) < 1:
        raise RuntimeError("Couldn't figure out Java Version!")
    return full_version


def _process_jvm_arg_entry(entry, values: dict[str, str]) -> list[str]:
    """
    Process an element from the JVM arguments list.

    Entries can be plain strings or dicts with `rules` and `value`.

    `values` is used to replace templates in the arguments.
    """
    if isinstance(entry, str):
        return [_substitute(entry, values)]
    elif isinstance(entry, dict):
        rules = entry.get("rules", [])
        if not library_manager.evaluate_rules(rules):
            return []
        value = entry.get("value", [])
        if isinstance(value, str):
            return [_substitute(value, values)]
        elif isinstance(value, list):
            return [_substitute(v, values) for v in value if v]
        else:
            log.warning(
                "Unexpected argument value type: '%s'", type(value).__name__
            )
    elif isinstance(entry, list):
        return [_substitute(v, values) for v in entry]

    log.warning("Unexpected argument type: '%s'", type(entry).__name__)
    return []


def _process_arg_entry(entry, values: dict[str, str], features: list[str]):
    """
    Process an element from the game arguments list.

    Entries can be strings or dicts with `rules` and `value`.

    `values` is used to replace templates in the arguments, while `features` is
    used to determine rule outcomes.

    When multiple rules are present, only one `"allow"`/`True` combo are
    required to add the argument to the final launch args.
    """
    if isinstance(entry, str):
        return _substitute(entry, values)
    elif isinstance(entry, dict):
        allowed = False
        for rule in entry.get("rules", []):
            action = rule.get("action") == "allow"
            features_present = False
            for feature in features:
                if feature in rule.get("features", {}).keys():
                    features_present = True
            if features_present == action:
                allowed = True
        if len(entry.get("rules", [])) < 1:
            # just in case
            allowed = True
        value = entry.get("value", [])
        if not allowed:
            return ""
        elif not value:
            return ""
        elif isinstance(value, str):
            return _substitute(value, values)
        elif isinstance(value, list):
            return " ".join([_substitute(v, values) for v in value if v])
        else:
            log.warning(
                "Skipping unexpected entry value type: '%s'",
                type(value).__name__,
            )
    elif isinstance(entry, list):
        return " ".join([_substitute(v, values) for v in entry])
    else:
        log.warning(
            "Skipping unexpected entry type: '%s'", type(entry).__name__
        )
    return ""


def _build_args(
    version_json: dict, values: dict[str, str], features: list[str]
):
    """Builds JVM and game args. Returns a tuple in order of `(jvm, game)`"""
    args = version_json.get("arguments", {})

    jvm_args: list[str] = []
    for entry in args.get("jvm", []):
        added_args = _process_jvm_arg_entry(entry, values)
        if added_args:
            jvm_args.extend(added_args)

    # new since 26.1
    # for entry in args.get("default-user-jvm", []):
    #     jvm_args.extend(_process_jvm_arg_entry(entry, values))

    game_args: list[str] = []
    for entry in args.get("game", []):
        added_args = _process_arg_entry(entry, values, features)
        if added_args:
            game_args.append(added_args)

    return jvm_args, game_args


def _build_legacy_args(
    version_json: dict, values: dict[str, str], features: list[str]
):
    """Builds JVM and game args. Returns a tuple in order of `(jvm, game)`"""
    raw_game_args: str = version_json.get(
        "minecraftArguments", LEGACY_LAUNCH_ARGS_DEFAULT
    )
    if "minecraftArguments" not in version_json:
        log.debug(
            "Using default launch args for legacy game versions. "
            "(minecraftArguments is empty)"
        )

    game_args = _substitute(raw_game_args, values).split()

    jar_path = os.path.join(
        paths.game,
        "versions",
        version_json["id"],
        f"{version_json['id']}.jar",
    )

    default_jvm_args = [
        f"-Djava.library.path={values["natives_directory"]}",
        f"-Dminecraft.launcher.brand={constants.LAUNCHER_NAME}",
        f"-Dminecraft.launcher.version={constants.LAUNCHER_VERSION}",
        f"-Dminecraft.client.jar={jar_path}",
        "-cp",
        values["classpath"],
    ]

    return default_jvm_args, game_args


def build_launch_command(
    version: GameVersion,
    account: LauncherAccount,
    java_path: str,
    log4j_config: str | None,
    classpath: str,
    profile: LaunchProfile,
    apply_java2shell_fix: bool,
    **kwargs,
) -> list[str]:
    """
    Builds the full command to launch the game.

    Returns a list suitable for `subprocess.Popen`.
    """
    version_id: str = version.id
    if not version_id:
        raise ValueError("Version info missing expected value for 'id'")

    if not java_path:
        java_path = str(java_manager.find_java_exc(version.java_version))

    jar_path = version.jar_file.path

    asset_index_id: str = version.assets_index
    if not asset_index_id:
        raise ValueError(
            "Version info missing expected value for 'assets'"
            " or 'assetsIndex'"
        )

    if profile.game_dir:
        if not os.path.isdir(profile.game_dir):
            if not is_path_valid(profile.game_dir):
                raise ValueError(
                    f"Invalid game directory: {profile.game_dir!r}"
                )
            try:
                os.makedirs(profile.game_dir, exist_ok=True)
            except PermissionError as err:
                raise RuntimeError(
                    f"Couldn't create directory at {profile.game_dir!r} "
                    "due to lack of permissions "
                    f"(code: {err.strerror or err.errno})"
                ) from err
            except Exception as err:
                raise ValueError(
                    f"Couldn't create directory at {profile.game_dir!r} "
                    f"(original exception: {type(err).__name__})"
                ) from err
        game_dir = profile.game_dir
    else:
        game_dir = paths.game

    natives_dir: str = kwargs.get("natives_dir") or os.path.join(
        paths.game, "bin", version_id
    )
    if not os.path.isdir(natives_dir):
        os.makedirs(natives_dir, exist_ok=True)

    if not classpath:
        lib_list = version.libraries
        classpath = library_manager.build_classpath(lib_list, jar_path)

    if profile.resolution_height or profile.resolution_width:
        resolution_width = profile.resolution_width or 1024
        resolution_height = profile.resolution_height or 768
    else:
        resolution_width = None
        resolution_height = None

    if not account.token or not account.token_valid:
        raise ValueError(
            f"Account provided (gt {account.gamertag}) either "
            "has no token or an invalid token"
        )
    elif not account.profile:
        raise ValueError(
            f"Account provided (gt {account.gamertag}) has no profile"
        )

    values = {
        "auth_player_name": account.profile.name,
        "auth_uuid": account.token.uuid,
        "version_name": version_id,
        "version_type": version.type,
        "auth_access_token": account.token.access_token,
        "auth_session": _get_session_arg(account.token),
        "user_properties": "{}",
        "user_type": account.player_type,
        "assets_index_name": asset_index_id,
        "game_assets": os.path.join(paths.game, "assets", "virtual", "legacy"),
        "assets_root": os.path.join(paths.game, "assets"),
        "game_directory": game_dir,
        "clientid": str(random.randint(0, 0xFFFFFF)),
        "auth_xuid": account.xuid,
        "resolution_width": resolution_width,
        "resolution_height": resolution_height,
        "natives_directory": natives_dir.replace("\\", "/"),
        "classpath": classpath,
        "library_directory": os.path.join(paths.game, "libraries"),
        "launcher_name": constants.LAUNCHER_NAME,
        "launcher_version": constants.LAUNCHER_VERSION,
        "jar_path": jar_path,
        **kwargs,
    }

    features: list[str] = []
    if resolution_height or resolution_width:
        features.append("has_custom_resolution")
    if account.demo_mode:
        features.append("is_demo_user")

    if profile.mods_folder:
        mods_folder = profile.mods_folder.strip()
        if " " in mods_folder:
            if mods_folder[0] != '"' or mods_folder[-1] != '"':
                mods_folder = f'"{mods_folder}"'
        mods_folder_mode = profile.mods_folder_mode or "modsFolder"
        version.arguments_jvm.insert(
            -2, f"-Dfabric.{mods_folder_mode}={mods_folder}"
        )

    cmd: list[str] = [java_path]

    if constants.OS == "windows":
        cmd.extend(["-Dos.name=Windows 10", "-Dos.version=10.0"])

    # java2shell workaround
    if apply_java2shell_fix:
        cmd.extend(JAVA2SHELL_WORKAROUND)

    for arg in version.arguments_jvm:
        if isinstance(arg, JVMLaunchArg):
            if not arg.allowed():
                continue
            cmd.append(_substitute(arg.string(), values))
        else:
            cmd.append(_substitute(arg, values))

    cmd.extend([f"-Xms{profile.memory_min}", f"-Xmx{profile.memory_max}"])
    if profile.jvm_args:
        cmd.extend(profile.jvm_args.split(" "))

    if log4j_config and version.logging:
        cmd.append(version.logging.launch_arg.replace("${path}", log4j_config))

    cmd.append(version.main_class)

    cmd.extend(
        (
            _substitute(
                (arg.string() if not isinstance(arg, str) else arg),
                values,
            )
            for arg in version.arguments_game
            if isinstance(arg, str) or arg.get_result(features)
        )
    )

    if resolution_width and resolution_height and "--width" not in cmd:
        cmd.extend(["--width", str(resolution_width)])
    if resolution_width and resolution_height and "--height" not in cmd:
        cmd.extend(["--height", str(resolution_height)])

    cmd = remove_empty_strings(cmd)
    for arg in cmd:
        if "${" in arg and "}" in arg:
            log.warning(
                "Unhandled template literal in launch argument: %r", arg
            )

    return cmd


class LogParser:
    __slots__ = ("_parser", "_current_log_count", "_callback")

    ROOT_TAG = b'<root xmlns:log4j="mc">\n'
    EVENT_TAG = "{mc}Event"
    MSG_TAG = "{mc}Message"
    END = "end"
    DEFAULT_INFO = "INFO"
    reset_threshold = 500

    # instance attributes
    _parser: XMLPullParser
    _current_log_count: int
    _callback: Callable[[str, str, str, str, str], Any]

    def __init__(
        self, callback: Callable[[str, str, str, str, str], Any] | None = None
    ):
        self._callback = callback or self._default_callback_do_nothing
        self._init_or_reset_parser()

    def update(self, game_log: bytes | str):
        try:
            self._parser.feed(game_log)

            for event, el in self._parser.read_events():  # type: ignore
                assert isinstance(el, Element)
                if event == self.END and el.tag == self.EVENT_TAG:
                    msg = el.find(self.MSG_TAG)
                    if msg is not None:
                        self._callback(
                            el.get("logger", "<unknown logger>"),
                            el.get("timestamp", "0"),
                            el.get("level", "<unknown level>"),
                            el.get("thread", "<unknown thread>"),
                            msg.text or "",
                        )

                    del msg
                    el.clear()

                    self._current_log_count += 1
            if self._current_log_count >= self.reset_threshold:
                self._init_or_reset_parser()
        except Exception as err:
            log.error("XML parsing error:", exc_info=err)
            log.debug("Current log object: %r", game_log)
            log.info("Resetting parser")
            self._init_or_reset_parser()

    @property
    def callback(self):
        return self._callback

    @callback.setter
    def callback(self, new: Callable[[str, str, str, str, str], Any]):
        self._callback = new

    @callback.deleter
    def callback(self):
        self._callback = self._default_callback_do_nothing

    def _init_or_reset_parser(self):
        self._parser = XMLPullParser(["end"])
        self._current_log_count = 0
        self._parser.feed(self.ROOT_TAG)

    @staticmethod
    def _default_callback_do_nothing(*_: str):
        pass


class LaunchWorker(QObject):
    """
    Background worker for launching the game.

    We use Python's builtin `threading` module so that in the case the launcher
    is closed before the game is, we avoid a hard-crash from Qt by using a
    daemon thread that can safely quit without being instructed to, which is
    techincally a lot safer than using `QThread::terminate()`.
    """

    progress = Signal(
        str, float, float, bool
    )  # step label, current, total, is mb
    done = Signal(bool, str)  # successful, message
    status = Signal(str)  # status text
    game_closed = Signal(str)
    game_log = Signal(str, str, str, str, str)
    finished = Signal()
    _instance: LaunchWorker | None = None
    active: bool = False

    log = log.getChild("LaunchWorker")

    # instance attributes
    _ready_for_launch: bool
    installer: GameInstaller
    cwd: str | os.PathLike
    cmd: list[str]
    _p: subprocess.Popen[str] | None
    _callback: Callable[[str], None] | None
    _thread: threading.Thread
    used_already: bool

    def __init__(
        self,
        installer: GameInstaller,
        log_hook: Callable[[str], None] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        type(self).active = False
        self.used_already = False
        self._ready_for_launch = False
        self._callback = log_hook
        self.installer = installer
        self._p = None
        type(self)._instance = self

    @classmethod
    def get_instance(cls):
        if cls._instance:
            return cls._instance
        raise RuntimeError("Called without an active instance")

    def startup_process(self):
        if not self._ready_for_launch:
            raise RuntimeError(
                "startup_process() called on LaunchWorker before "
                "_ready_to_launch is True"
            )
        log.info("Launching Minecraft...")

        kwargs: dict = {}

        if constants.OS == "windows":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 1
            kwargs["startupinfo"] = si

        self._p = subprocess.Popen(
            self.cmd,
            cwd=self.cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            universal_newlines=True,
            bufsize=1,
            encoding="utf-8",
            errors="backslashreplace",
            **kwargs,
        )

        log.info("Minecraft started; PID: %d", self._p.pid)
        return

    def start_logging_thread(self):
        """
        Establishes the logging loop and waiting after the game launches.
        """
        assert self._p is not None

        if self._p.poll() is None:
            self.done.emit(True, "Minecraft launched successfully.")
        else:
            if not self._p.returncode:
                self.log.warning(
                    "Game hasn't given a return code, did it launch?"
                )
                self.done.emit(True, "Unknown status")
            else:
                self.done.emit(
                    False, "Unknown error (return %d)", self._p.returncode
                )

        if config.show_logs_on_home and not self._callback:
            self._callback = self.game_log.emit
        elif not self._callback:

            def callback(*args): ...

            self._callback = callback

        self._thread = threading.Thread(
            target=self._start_log_loop, daemon=True
        )
        self._thread.start()

    def _log_loop(self) -> None:
        # this is messy as hell, but it *should* be able to not hang the game
        # on a worst-case-scenario happening.
        assert self._p
        if self._p.stdout:
            parser = LogParser(self.game_log.emit)
            try:
                for line in iter(self._p.stdout.readline, ""):
                    try:
                        parser.update(line)
                    except Exception as err:  # parser should reset itself
                        self.log.error(
                            "Failed to handle stdout line:", exc_info=err
                        )
                        continue
            except Exception as err:
                self.log.error(
                    "Error whilst reading from _p.stdout:", exc_info=err
                )
            finally:
                if not self._p.stdout.closed:
                    self._p.stdout.close()
                del parser
        returncode: int = self._p.wait()
        self.log.info("Game process returned with code %d", returncode)
        if returncode == 0:
            if config.redownload_option > 1:
                config.redownload_option = JarRedownloadBehavior.NEVER
        self.game_closed.emit(str(returncode))

    def _start_log_loop(self):
        try:
            self._log_loop()
        finally:
            type(self).active = False

    def bootstrap(self):
        """
        Main process. Cannot be run before the installer (self.installer) is
        finished (a check is in `start()` for this.)
        """
        if self.active:
            log.warning("Tried to start the game twice! Ignoring")
            return
        type(self).active = True
        self.version_json = self.installer.version
        self.launch_profile = self.installer.profile
        self.account = account_man.active
        self.java_executable_path = self.installer.java_bin
        self.jar_path = self.installer.version.jar_file.path
        if self.installer.profile.java_path:
            self.uses_default_java = False
        else:
            self.uses_default_java = True
        result = subprocess.run(
            [
                self.installer.profile.java_path or self.installer.java_bin,
                "-version",
            ],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            jre_version_id = parse_jre_version_text(result.stdout.decode())
            jre_version = jre_version_id
        except Exception as err:
            log.warning(
                "Couldn't parse JRE version, can't apply Java2Shell fix!",
                exc_info=err,
            )
            self.apply_java2shell_fix = False
        else:
            self.apply_java2shell_fix = is_affected_by_jvm2shell(jre_version)

        if self.installer.version.logging:
            self.log4j_cfg_path = self.installer.version.logging.path
        else:
            self.log4j_cfg_path = None
        self.libraries = self.installer.version.libraries
        self.natives_dir = os.path.join(
            paths.game,
            "bin",
            self.version_json.inherits_from or self.version_json.id,
        )

        # this is probably the one thing that can't catastrophically fail
        classpath = library_manager.build_classpath(
            self.libraries, self.jar_path
        )

        # DO NOT add reauthentication logic here. we do this in LauncherApp
        # before even the thought of running this is conjured.

        if not self.account:
            raise RuntimeError("LaunchWorker started with no account active")

        if not self.account.token:
            raise RuntimeError(
                "LaunchWorker started whilst the passed account has no token"
            )
        if not self.account.profile:
            raise RuntimeError(
                "LaunchWorker started whilst the passed account has no profile"
            )

        self.status.emit("Launching Minecraft...")
        self.cmd = build_launch_command(
            self.version_json,
            self.account,
            self.java_executable_path,
            self.log4j_cfg_path,
            classpath,
            self.launch_profile,
            natives_dir=self.natives_dir,
            apply_java2shell_fix=self.apply_java2shell_fix,
        )
        logged_cmd = " ".join(self.cmd).replace(
            self.account.token.access_token, "[REDACTED]"
        )
        self.log.info("Launch command: '%s'", logged_cmd)

        # store the CWD for debugging crashes:
        if self.launch_profile.game_dir:
            self.cwd = self.launch_profile.game_dir
        else:
            self.cwd = paths.game

        self._ready_for_launch = True

        self.startup_process()
        self.start_logging_thread()
        return

    def run(self):
        try:
            self.bootstrap()
        except Exception as err:
            log.error("Error in LaunchWorker bootstrap():", exc_info=err)
            type(self).active = False

    @Slot(bool)
    def start_if_success(self, success: bool):
        if self.used_already:
            return
        self.used_already = True
        if success:
            self.run()
        else:
            return

    def _get_hspid_log(self):
        if not self._p:
            log.warning(
                "_get_hspid_log() called too early! "
                "No Popen() instance present."
            )
            return
        pid = self._p.pid
        game_dir: str = self.launch_profile.game_dir or paths.game
        pattern = f"hs_err_pid{pid}.log"
        hserr_log_paths = (
            os.path.join(game_dir, pattern),
            os.path.join(constants.JVM_TEMP_DIR, pattern),
            # only if the argument is supplied (remove if that doesn't get
            # implemented):
            os.path.join(game_dir, "crash-reports", pattern),
        )
        log_file: str | None = None
        for path in hserr_log_paths:
            if os.path.isfile(path):
                # compare timestamp, we want the newest one:
                if log_file is not None:
                    existing_lstat = os.lstat(log_file)
                    new_lstat = os.lstat(path)
                    if existing_lstat.st_mtime > new_lstat.st_mtime:
                        continue
                log_file = path

        if not log_file:
            log.warning(
                "Couldn't get JVM crash log! Locations checked:\n%s",
                "\n".join(f'"  {x}"' for x in hserr_log_paths),
            )

        return log_file
