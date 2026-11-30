from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from errno import ENOTEMPTY
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, overload

from .config import BuildConfig

_config = BuildConfig()
BUILD_CACHE_DIR = _config.cache_dir
BUILD_DIR = _config.build_dir or _config.cache_dir / "build"
MAKE_PROCESSORS = _config.jobs
REPO_BRANCH = _config.revision
REPO_DIR = _config.checkout_dir or _config.cache_dir / "source"
REPO_URLS = dict(_config.repo_urls)
SOURCE_DIR = _config.source_dir


def configure(config: BuildConfig) -> None:
    global \
        BUILD_CACHE_DIR, \
        BUILD_DIR, \
        MAKE_PROCESSORS, \
        REPO_BRANCH, \
        REPO_DIR, \
        REPO_URLS, \
        SOURCE_DIR
    BUILD_CACHE_DIR = config.cache_dir
    BUILD_DIR = config.build_dir or config.cache_dir / "build"
    MAKE_PROCESSORS = config.jobs
    REPO_BRANCH = config.revision
    REPO_DIR = config.checkout_dir or config.cache_dir / "source"
    REPO_URLS = dict(config.repo_urls)
    SOURCE_DIR = config.source_dir


logger = logging.getLogger(__name__)
# build_dir -> build key currently installed there
_BUILD_STATE: dict[Path, dict[str, Any]] = {}
_BUILD_METADATA_FILE = ".dales-build.json"
_BUILD_METADATA_VERSION = 1
_FETCHCONTENT_GIT_TAG = re.compile(r"^(?P<indent>\s*)GIT_TAG[^\n]*$", re.MULTILINE)
_CMAKE_FALLBACKS = (Path("/opt/homebrew/bin/cmake"), Path("/usr/local/bin/cmake"))
_SOURCE_SUBMODULES: dict[str, tuple[str, ...]] = {
    "external/RRTMG/RRTMG_LW": ("aer_rt_utils", "modules", "src"),
    "external/RRTMG/RRTMG_SW": ("modules", "src"),
}
RepoUrl = str | Path


def _find_cmake() -> str:
    cmake = shutil.which("cmake")
    if cmake:
        return cmake
    for candidate in _CMAKE_FALLBACKS:
        cmake = shutil.which(str(candidate))
        if cmake:
            return cmake
    raise FileNotFoundError(
        "CMake was not found on PATH or in the standard Homebrew locations. "
        "Install CMake or add its bin directory to PATH."
    )


def _check_build_tools(spec: BuildSpec) -> dict[str, str | None]:
    try:
        cmake = _find_cmake()
    except FileNotFoundError:
        cmake = None
    tools = {
        "CMake": cmake,
        "Make": shutil.which("make"),
        "Git": shutil.which("git") if spec.source_dir is None else None,
    }
    for name, executable in tools.items():
        if name == "Git" and spec.source_dir is not None:
            logger.info("Build tool Git: NOT REQUIRED for local source")
        else:
            logger.info(
                "Build tool %s: %s",
                name,
                f"FOUND ({executable})" if executable else "NOT FOUND",
            )

    missing = [
        name
        for name, executable in tools.items()
        if executable is None and not (name == "Git" and spec.source_dir is not None)
    ]
    if missing:
        raise FileNotFoundError(
            "Required build tool(s) not found: " + ", ".join(missing)
        )
    return tools


@dataclass(frozen=True)
class BuildSpec:
    revision: str = field(default_factory=lambda: REPO_BRANCH)
    precision: str = "DP"
    source_dir: Path | None = field(default_factory=lambda: SOURCE_DIR)

    def __post_init__(self) -> None:
        precision = self.precision.upper()
        if precision not in {"SP", "DP"}:
            raise ValueError(
                f"Unsupported precision {precision!r}; expected 'SP' or 'DP'"
            )
        object.__setattr__(self, "precision", precision)
        if self.source_dir is not None:
            source_dir = Path(self.source_dir).expanduser().resolve()
            if not (source_dir / "CMakeLists.txt").is_file():
                raise ValueError(
                    f"Source directory must contain CMakeLists.txt: {source_dir}"
                )
            object.__setattr__(self, "source_dir", source_dir)


def build_dir_for(spec: BuildSpec) -> Path:
    if spec.source_dir is not None:
        source_key = sha256(str(spec.source_dir).encode()).hexdigest()[:16]
        return BUILD_CACHE_DIR / f"{spec.precision.lower()}-local-{source_key}"
    return BUILD_CACHE_DIR / f"{spec.precision.lower()}-{spec.revision}"


def cmake_options_for(spec: BuildSpec) -> dict[str, str]:
    return {
        "ENABLE_FP32_FIELDS": "TRUE" if spec.precision == "SP" else "FALSE",
    }


def resolve_revision(spec: BuildSpec) -> str | None:
    if spec.source_dir is not None:
        return None
    remote_name, separator, branch = spec.revision.partition("/")
    if separator and remote_name in REPO_URLS:
        try:
            output = run_git(
                "ls-remote",
                "--exit-code",
                normalize_repo_urls(REPO_URLS)[remote_name],
                f"refs/heads/{branch}",
                capture_output=True,
            ).stdout
        except subprocess.CalledProcessError:
            return None
        return output.split(maxsplit=1)[0] if output.strip() else None

    if re.fullmatch(r"[0-9a-fA-F]{40}", spec.revision):
        return spec.revision.lower()
    return None


def normalize_repo_urls(repo_urls: Mapping[str, RepoUrl]) -> dict[str, str]:
    normalized = {}
    for remote_name, repo_url in repo_urls.items():
        if isinstance(repo_url, Path):
            normalized[remote_name] = str(repo_url.expanduser().resolve())
            continue
        local_path = Path(repo_url).expanduser()
        normalized[remote_name] = (
            str(local_path.resolve()) if local_path.is_dir() else repo_url
        )
    return normalized


def moduser_sha256(moduser: Path | None) -> str | None:
    return sha256(moduser.read_bytes()).hexdigest() if moduser is not None else None


def build_metadata(
    spec: BuildSpec, commit: str | None, moduser: Path | None
) -> dict[str, Any]:
    metadata = {
        "version": _BUILD_METADATA_VERSION,
        "revision": spec.revision,
        "commit": commit,
        "precision": spec.precision,
        "cmake_options": cmake_options_for(spec),
        "moduser_sha256": moduser_sha256(moduser),
    }
    if spec.source_dir is not None:
        metadata["source_dir"] = str(spec.source_dir)
    return metadata


def read_build_metadata(build_dir: Path) -> dict[str, Any] | None:
    try:
        metadata = json.loads((build_dir / _BUILD_METADATA_FILE).read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return metadata if isinstance(metadata, dict) else None


def write_build_metadata(build_dir: Path, metadata: dict[str, Any]) -> None:
    (build_dir / _BUILD_METADATA_FILE).write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n"
    )


def cached_build_matches(
    build_dir: Path,
    expected_metadata: Mapping[str, Any] | None,
    artifacts: tuple[Path, ...],
) -> bool:
    return (
        expected_metadata is not None
        and bool(artifacts)
        and all(path.is_file() for path in artifacts)
        and read_build_metadata(build_dir) == expected_metadata
    )


def build_variant(
    spec: BuildSpec,
    *,
    variant: str,
    target: str,
    prepare_source: Callable[[Path, Path], None],
    artifacts: Callable[[Path], tuple[Path, ...]],
    identity: Mapping[str, Any],
    options: Mapping[str, str],
    moduser: Path | None = None,
    capture_output: bool = False,
) -> tuple[str, tuple[Path, ...]]:
    if spec.source_dir is not None:
        raise ValueError("Build variants require an isolated Git revision")
    if not re.fullmatch(r"[a-z][a-z0-9-]*", variant):
        raise ValueError(f"Invalid build variant: {variant!r}")
    _check_build_tools(spec)
    cmake = _find_cmake()
    moduser = Path(moduser).resolve() if moduser is not None else None
    root = BUILD_CACHE_DIR / variant / build_dir_for(spec).relative_to(BUILD_CACHE_DIR)
    source = root / "source"
    root.mkdir(parents=True, exist_ok=True)
    commit = resolve_revision(spec)
    source_ready = False
    if commit is None:
        sparse_clone(REPO_URLS, source, spec.revision)
        commit = run_git(
            "rev-parse", "HEAD", cwd=source, capture_output=True
        ).stdout.strip()
        source_ready = True
    variant_metadata = {
        "variant": variant,
        "target": target,
        "variant_options": dict(options),
        "variant_identity": dict(identity),
    }
    expected = build_metadata(spec, commit, moduser) | variant_metadata
    build_key = sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()[:16]
    build = root / "builds" / build_key
    available = artifacts(build)
    if cached_build_matches(build, expected, available):
        logger.debug("Reusing %s build at %s", variant, build)
        _BUILD_STATE[build.resolve()] = expected
        return commit, available

    build.mkdir(parents=True, exist_ok=True)
    write_build_metadata(build, {"incomplete": True})
    if not source_ready:
        sparse_clone(REPO_URLS, source, spec.revision)
    checked_out = run_git(
        "rev-parse", "HEAD", cwd=source, capture_output=True
    ).stdout.strip()
    if checked_out != commit:
        raise RuntimeError(f"Revision {spec.revision} changed during the build; retry")
    if moduser is not None:
        apply_moduser(moduser, source)
    prepare_source(source, build)
    cmake_options = cmake_options_for(spec) | dict(options)
    commands = [
        [
            cmake,
            "-S",
            str(source),
            "-B",
            str(build),
            *(f"-D{name}={value}" for name, value in cmake_options.items()),
        ],
        [
            cmake,
            "--build",
            str(build),
            "--target",
            target,
            "--parallel",
            str(MAKE_PROCESSORS),
        ],
    ]
    if capture_output:
        build_log = build / "driver-build.log"
        print(f"  building {spec.revision}; build log: {build_log}", flush=True)
        try:
            with build_log.open("w") as log:
                for command in commands:
                    subprocess.run(
                        command, check=True, stdout=log, stderr=subprocess.STDOUT
                    )
        except subprocess.CalledProcessError as error:
            raise RuntimeError(
                f"Build failed for {spec.revision}; see {build_log}"
            ) from error
    else:
        for command in commands:
            subprocess.run(command, check=True)
    available = artifacts(build)
    if not available or not all(path.is_file() for path in available):
        raise RuntimeError(f"Missing or ambiguous {variant} build artifacts in {build}")
    if build_metadata(spec, commit, moduser) | variant_metadata != expected:
        raise RuntimeError("Build inputs changed during compilation; retry")
    write_build_metadata(build, expected)
    _BUILD_STATE[build.resolve()] = expected
    return commit, available


class SourceSynchronizationError(RuntimeError):
    """Raised when the initial source synchronization and its refresh both fail."""


@overload
def run_git(
    *arguments: str, cwd: Path | None = None, capture_output: Literal[True]
) -> subprocess.CompletedProcess[str]: ...


@overload
def run_git(
    *arguments: str,
    cwd: Path | None = None,
    capture_output: Literal[False] = False,
) -> None: ...


def run_git(
    *arguments: str, cwd: Path | None = None, capture_output: bool = False
) -> subprocess.CompletedProcess[str] | None:
    command = ["git", *arguments]
    logger.debug("Running %s", " ".join(command))
    output = subprocess.run(
        command, cwd=cwd, check=False, text=True, capture_output=True, shell=False
    )
    if output.returncode != 0:
        logger.error("Git command failed with return code %s", output.returncode)
        logger.error("Git command output:\n%s", output.stdout)
        logger.error("Git command error output:\n%s", output.stderr)
        raise subprocess.CalledProcessError(
            returncode=output.returncode,
            cmd=command,
            output=output.stdout,
            stderr=output.stderr,
        )
    if capture_output:
        return output
    return None


def sparse_clone(repo_urls: Mapping[str, RepoUrl], repo_dir: Path, branch: str) -> Path:
    repo_dir = Path(repo_dir)
    repo_urls = normalize_repo_urls(repo_urls)
    origin_url = repo_urls["origin"]
    logger.debug(
        "Synchronizing source repository remotes %s at ref %s into %s",
        repo_urls,
        branch,
        repo_dir,
    )
    if repo_dir.exists():
        logger.debug("Using existing source repository at %s", repo_dir)
    else:
        logger.debug(
            "Cloning origin %s with no checkout",
            origin_url,
        )
        run_git(
            "clone",
            "--depth",
            "1",
            "--filter=blob:none",
            "--no-single-branch",
            "--no-checkout",
            origin_url,
            str(repo_dir),
        )

    update_repository_remotes(repo_urls, repo_dir)

    logger.debug("Fetching configured remotes at depth 1 without blobs")
    for remote_name in repo_urls:
        run_git(
            "-c",
            f"extensions.partialClone={remote_name}",
            "fetch",
            "--depth",
            "1",
            "--filter=blob:none",
            remote_name,
            cwd=repo_dir,
        )
    included_paths = ["src", "cmake", "patches"]
    logger.debug(
        "Configuring cone sparse checkout with root files and directories: %s",
        included_paths,
    )
    run_git("sparse-checkout", "init", "--cone", cwd=repo_dir)
    run_git("sparse-checkout", "set", *included_paths, cwd=repo_dir)

    logger.debug("Checking out branch %s", branch)
    try:
        run_git("checkout", "--force", branch, cwd=repo_dir)
    except subprocess.CalledProcessError as checkout_error:
        for remote_name in repo_urls:
            try:
                logger.debug("Fetching ref %s directly from %s", branch, remote_name)
                run_git(
                    "-c",
                    f"extensions.partialClone={remote_name}",
                    "fetch",
                    "--depth",
                    "1",
                    "--filter=blob:none",
                    remote_name,
                    branch,
                    cwd=repo_dir,
                )
                run_git("checkout", "--force", "FETCH_HEAD", cwd=repo_dir)
                break
            except subprocess.CalledProcessError:
                continue
        else:
            raise checkout_error
    prepare_submodules(repo_dir)
    patch_cmake_git_dependencies(repo_dir)
    logger.debug("Source repository is ready at %s on branch %s", repo_dir, branch)
    return repo_dir


def update_repository_remotes(repo_urls: Mapping[str, str], repo_dir: Path) -> None:
    remotes = run_git("remote", cwd=repo_dir, capture_output=True).stdout.splitlines()
    for remote_name, remote_url in repo_urls.items():
        if remote_name in remotes:
            current_url = run_git(
                "remote", "get-url", remote_name, cwd=repo_dir, capture_output=True
            ).stdout.strip()
            if current_url != remote_url:
                logger.debug(
                    "Updating remote %s URL from %s to %s",
                    remote_name,
                    current_url,
                    remote_url,
                )
                run_git("remote", "set-url", remote_name, remote_url, cwd=repo_dir)
        else:
            logger.debug("Adding remote %s with URL %s", remote_name, remote_url)
            run_git("remote", "add", remote_name, remote_url, cwd=repo_dir)


def prepare_submodules(repo_dir: Path) -> None:
    repo_dir = Path(repo_dir)
    logger.debug("Initializing shallow source submodule external/ecbuild")
    run_git(
        "submodule",
        "update",
        "--init",
        "--depth",
        "1",
        "--filter=blob:none",
        "--recommend-shallow",
        "--",
        "external/ecbuild",
        cwd=repo_dir,
    )
    for submodule_path, included_paths in _SOURCE_SUBMODULES.items():
        prepare_sparse_submodule(repo_dir, submodule_path, included_paths)


def prepare_sparse_submodule(
    repo_dir: Path, submodule_path: str, included_paths: tuple[str, ...]
) -> None:
    submodule_dir = Path(repo_dir) / submodule_path
    revision = run_git(
        "rev-parse", f"HEAD:{submodule_path}", cwd=repo_dir, capture_output=True
    ).stdout.strip()
    url = run_git(
        "config",
        "--file",
        ".gitmodules",
        f"submodule.{submodule_path.replace('external/', 'src/', 1) if 'RRTMG/' in submodule_path else submodule_path}.url",
        cwd=repo_dir,
        capture_output=True,
    ).stdout.strip()

    if not (submodule_dir / ".git").exists():
        shutil.rmtree(submodule_dir, ignore_errors=True)
        run_git("init", str(submodule_dir))
        run_git("remote", "add", "origin", url, cwd=submodule_dir)
        run_git("sparse-checkout", "init", "--cone", cwd=submodule_dir)
        run_git("sparse-checkout", "set", *included_paths, cwd=submodule_dir)

    logger.debug("Fetching source-only submodule %s at %s", submodule_path, revision)
    run_git(
        "-c",
        "extensions.partialClone=origin",
        "fetch",
        "--depth",
        "1",
        "--filter=blob:none",
        "origin",
        revision,
        cwd=submodule_dir,
    )
    run_git("checkout", "--detach", "--force", "FETCH_HEAD", cwd=submodule_dir)


def patch_cmake_git_dependencies(source_dir: Path) -> None:
    options = (
        "GIT_SHALLOW TRUE\n"
        "{indent}GIT_CONFIG extensions.partialClone=origin "
        "remote.origin.promisor=true "
        "remote.origin.partialclonefilter=blob:none"
    )
    for cmake_file in sorted((Path(source_dir) / "cmake").glob("*.cmake")):
        contents = cmake_file.read_text()
        if "FetchContent_Declare" not in contents or "GIT_SHALLOW" in contents:
            continue

        def add_clone_options(match: re.Match[str]) -> str:
            indent = match.group("indent")
            return f"{match.group(0)}\n{indent}{options.format(indent=indent)}"

        patched_contents = _FETCHCONTENT_GIT_TAG.sub(add_clone_options, contents)
        if patched_contents != contents:
            logger.debug("Enabling shallow partial clones in %s", cmake_file)
            cmake_file.write_text(patched_contents)


def refresh_source_dir(
    repo_urls: Mapping[str, RepoUrl], repo_dir: Path, branch: str
) -> Path:
    repo_dir = Path(repo_dir)
    if repo_dir.exists():
        logger.debug("Removing source directory %s before refresh", repo_dir)
        try:
            shutil.rmtree(repo_dir)
        except OSError as error:
            if error.errno != ENOTEMPTY:
                raise
            logger.debug(
                "Source directory changed during removal; retrying cleanup of %s",
                repo_dir,
            )
            shutil.rmtree(repo_dir)
    logger.debug("Refreshing source repository remotes at branch %s", branch)
    return sparse_clone(repo_urls, repo_dir, branch)


def prepare_build_dir(
    build_dir: Path, spec: BuildSpec, moduser: Path | None = None
) -> None:
    build_dir = Path(build_dir)
    logger.debug(
        "Preparing build directory %s from revision %s (%s)",
        build_dir,
        spec.revision,
        spec.precision,
    )
    source_dir = spec.source_dir if spec.source_dir is not None else REPO_DIR
    if spec.source_dir is None:
        sparse_clone(REPO_URLS, source_dir, spec.revision)

    if moduser is not None:
        apply_moduser(moduser, source_dir)

    logger.debug(
        "Configuring CMake build directory %s from source %s", build_dir, source_dir
    )
    options = [
        f"-D{name}={value}" for name, value in cmake_options_for(spec).items()
    ]  # arcs -ftest-coverage'"]
    subprocess.run(
        [_find_cmake(), "-S", str(source_dir), "-B", str(build_dir), *options],
        check=True,
    )


def apply_moduser(moduser: Path, repo_dir: Path | None = None) -> None:
    """Overwrite the source moduser with a case-specific one.

    The next sparse_clone restores it via `git checkout --force`.
    """
    target = (
        Path(repo_dir if repo_dir is not None else REPO_DIR) / "src" / "moduser.f90"
    )
    logger.debug("Replacing %s with case-specific %s", target, moduser)
    shutil.copyfile(moduser, target)


def refresh_build_dir(
    build_dir: Path, spec: BuildSpec, moduser: Path | None = None
) -> None:
    build_dir = Path(build_dir)
    if build_dir.exists():
        logger.debug("Removing build directory %s before refresh", build_dir)
        shutil.rmtree(build_dir.as_posix())
    logger.debug(
        "Reconfiguring refreshed build directory %s from revision %s",
        build_dir,
        spec.revision,
    )
    prepare_build_dir(build_dir, spec, moduser)


def make(build_dir: Path) -> None:
    logger.debug("Building in %s using %s processors", build_dir, MAKE_PROCESSORS)
    subprocess.run(
        f"make -j{MAKE_PROCESSORS}",
        cwd=build_dir,
        shell=True,
        check=True,
    )


def build_dales(
    spec: BuildSpec | None = None,
    build_dir: Path | None = None,
    moduser: Path | None = None,
) -> Path:
    spec = spec if spec is not None else BuildSpec()
    _check_build_tools(spec)
    build_dir = Path(build_dir) if build_dir is not None else build_dir_for(spec)
    moduser = Path(moduser).resolve() if moduser is not None else None
    executable = build_dir / "bin" / "dales"
    if spec.source_dir is not None:
        target = spec.source_dir / "src" / "moduser.f90"
        original_moduser = target.read_bytes() if moduser is not None else None
        try:
            try:
                prepare_build_dir(build_dir, spec, moduser)
                make(build_dir)
            except subprocess.CalledProcessError:
                logger.exception("Local build failed; refreshing %s", build_dir)
                refresh_build_dir(build_dir, spec, moduser)
                make(build_dir)
        finally:
            if original_moduser is not None:
                target.write_bytes(original_moduser)
        metadata = build_metadata(spec, None, moduser)
        if executable.is_file():
            write_build_metadata(build_dir, metadata)
        _BUILD_STATE[build_dir.resolve()] = metadata
        return executable
    requested_commit = resolve_revision(spec)
    expected_metadata = (
        build_metadata(spec, requested_commit, moduser) if requested_commit else None
    )
    if cached_build_matches(build_dir, expected_metadata, (executable,)):
        assert expected_metadata is not None
        logger.debug(
            "Reusing persisted build for directory %s at commit %s",
            build_dir,
            requested_commit,
        )
        _BUILD_STATE[build_dir.resolve()] = expected_metadata
        return executable

    try:
        prepare_build_dir(build_dir, spec, moduser)
        make(build_dir)
    except subprocess.CalledProcessError:
        logger.exception(
            "CMake or Make failed for branch %s; refreshing build directory %s",
            spec.revision,
            build_dir,
        )
        refresh_build_dir(build_dir, spec, moduser)
        make(build_dir)
    commit = run_git(
        "rev-parse", "HEAD", cwd=REPO_DIR, capture_output=True
    ).stdout.strip()
    completed_metadata = build_metadata(spec, commit, moduser)
    if executable.is_file():
        write_build_metadata(build_dir, completed_metadata)
    _BUILD_STATE[build_dir.resolve()] = completed_metadata
    return executable


def configure_build_logging(
    log_path: Path | str = "build.log", stream: bool = True
) -> None:
    formatter = logging.Formatter("%(levelname)s %(name)s: %(message)s")
    file_handler = logging.FileHandler(log_path, mode="w")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    if stream:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False


if __name__ == "__main__":
    configure_build_logging()
    build_dales(build_dir=BUILD_DIR)
