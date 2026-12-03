from collections.abc import Callable
import logging
import os
import sys

from packaging.version import InvalidVersion, Version

from launcher import paths
from launcher.back.download_helpers import RunnableDownloader

from .java_file import JavaFile

log = logging.getLogger(__name__)

JAVA2SHELL_MIN_EXPLOIT = Version("17.0.6")
JAVA2SHELL_AFFECTED_VERSIONS_EOL = {18, 19, 20, 22, 23, 24, 26}
JAVA2SHELL_FIXED_VERSIONS = {
    17: Version("17.0.21.1"),
    21: Version("21.0.13.1"),
    25: Version("25.0.5.1"),
    27: Version("27.0.1.1"),
}


class JavaVersion:
    __slots__ = (
        "name",
        "version_id",
        "files",
        "directories",
        "executable_path",
    )

    def __init__(
        self,
        name: str,
        version_id: str,
        files: list[JavaFile],
        directories: list[str],
        bin_path: str,
    ):
        self.name = name
        self.version_id = version_id
        self.files = files
        self.directories = directories
        self.executable_path = os.path.join(
            paths.jre_path, self.name, *bin_path.split("/")
        )
        if not self.executable_path:
            log.warning("Couldn't determine executable path, guessing it.")

    @classmethod
    def parse(cls, version: str, version_id: str, files: dict[str, dict]):
        if "files" in files and "type" not in files["files"]:
            files = files["files"]
        file_list: list[JavaFile] = []
        bin_path = ""
        for name, file in files.items():
            if file.get("type") == "file":
                file_list.append(JavaFile.parse(version, name, file))
            else:
                continue
            if not bin_path:
                # hoping nuitka filters these depending on the platform
                if sys.platform == "win32" and name.lower().endswith(
                    "minecraftjava.exe"
                ):
                    bin_path = name
                if sys.platform == "win32" and name.lower().endswith(
                    "javaw.exe"
                ):
                    bin_path = name
                if sys.platform != "win32" and name.lower().endswith("javaw"):
                    bin_path = name
                elif sys.platform != "win32" and name.lower().endswith("java"):
                    bin_path = name
        if not bin_path:
            log.warning("Couldn't determine javaw path, guessing it.")
            if sys.platform == "win32":
                bin_path = "bin/javaw.exe"
            else:
                bin_path = "bin/javaw"
        directories = [
            os.path.join(paths.jre_path, name, *name.split("/"))
            for name, file in files.items()
            if file.get("type") == "directory"
        ]
        return cls(version, version_id, file_list, directories, bin_path)

    @property
    def executables(self) -> set[JavaFile]:
        """All files that need to be marked as exeuctable on POSIX systems."""
        return set(f for f in self.files if f.executable)

    def get_downloads(
        self, callback: Callable[[int, int], None] | None = None
    ) -> set[RunnableDownloader]:
        """Returns a list of runnable downloaders for all files."""
        dls = set()
        lzma_count = 0
        raw_count = 0
        file_count = len(self.files)
        for file in self.files:
            file_path = file.path
            if file.lzma:
                lzma_count += 1
                url = file.lzma.url
                sha1 = file.raw.sha1
                use_lzma = True
            else:
                raw_count += 1
                url = file.raw.url
                sha1 = file.raw.sha1
                use_lzma = False

            check_hash = bool(sha1)
            dls.add(
                RunnableDownloader(
                    url,
                    file_path,
                    sha1,
                    use_lzma,
                    (
                        (lambda c, t=file_count: callback(c, t))
                        if callback
                        else None
                    ),
                    check_hash,
                )
            )
        log.debug(
            "Java %s: Files with LZMA downloads available: %d; "
            "Files without compression available: %d",
            self.version_id,
            lzma_count,
            raw_count,
        )
        return dls

    def create_directories(self):
        for dir_ in self.directories:
            if os.path.isdir(dir_):
                continue
            os.makedirs(dir_, exist_ok=True)

    @property
    def is_affected_by_jvm2shell(self):
        return is_affected_by_jvm2shell(self.version_id)


def is_affected_by_jvm2shell(version_id: str):
    if version_id.startswith("8u"):
        return "-perf" in version_id

    try:
        pversion = Version(version_id)
    except InvalidVersion as err:
        log.warning(
            "Failed to parse Java version, treating as exploitable version.",
            exc_info=err,
        )
        return True

    if pversion < JAVA2SHELL_MIN_EXPLOIT:
        return False
    elif pversion.major in JAVA2SHELL_AFFECTED_VERSIONS_EOL:
        return True
    elif pversion < JAVA2SHELL_FIXED_VERSIONS[pversion.major]:
        return True

    return False
