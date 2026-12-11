"""Raw D365 builds recorded by the local package installer."""

from pathlib import Path
import re
import stat
from typing import Any

from .d365 import Session


RECORD_NAMES = re.compile(
    r"dynamicsax-(?P<package>applicationsuite|applicationplatform)"
    r"(?:-compile|-develop)?(?:\.(?P<version>.*))?",
    re.IGNORECASE,
)
BUILD_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+){2,3}")


def installed_builds(session: Session) -> dict[str, Any]:
    """Read package installation records under the metadata root reported at startup."""
    result: dict[str, Any] = {"source": "d365fo.tools MetaDataDir / InstallationRecords"}
    state = session.state
    session_state = state.get("state", "unknown")
    if session_state != "ready":
        return {**result, "status": "unavailable", "reason": f"PowerShell session is {session_state}"}
    directory = state.get("metadata_dir")
    if not directory:
        return {**result, "status": "missing", "reason": "no D365 metadata path reported"}
    if not isinstance(directory, str) or not Path(directory).is_absolute():
        return {**result, "status": "unreadable", "reason": "invalid D365 metadata path"}
    root = Path(directory) / "InstallationRecords"
    result["directory"] = str(root)
    builds: dict[str, list[tuple[str, str]]] = {"applicationsuite": [], "applicationplatform": []}
    unrecognized: dict[str, list[str]] = {"applicationsuite": [], "applicationplatform": []}
    try:
        for entry in root.iterdir():
            match = RECORD_NAMES.fullmatch(entry.name)
            if not match:
                continue
            try:
                is_directory = stat.S_ISDIR(entry.stat(follow_symlinks=False).st_mode)
            except FileNotFoundError:
                continue
            package, version = match["package"].lower(), match["version"]
            if is_directory and version and BUILD_NUMBER.fullmatch(version):
                builds[package].append((version, entry.name))
            else:
                unrecognized[package].append(entry.name)
    except FileNotFoundError:
        return {**result, "status": "missing", "reason": "InstallationRecords directory not found"}
    except OSError as error:
        return {**result, "status": "unreadable", "reason": type(error).__name__}

    for component, package in (("application", "applicationsuite"), ("platform", "applicationplatform")):
        records = builds[package]
        versions = sorted({build for build, _ in records})
        names = sorted(name for _, name in records)
        if unrecognized[package]:
            result[component] = {"status": "ambiguous" if versions else "unrecognized", "builds": versions,
                                 "records": names, "unrecognized_records": sorted(unrecognized[package])}
        elif not versions:
            result[component] = {"status": "missing"}
        elif len(versions) == 1:
            result[component] = {"status": "found", "build": versions[0], "records": names}
        else:
            result[component] = {"status": "ambiguous", "builds": versions, "records": names}
    return result
