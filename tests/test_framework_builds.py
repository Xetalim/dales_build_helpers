import subprocess
import logging
from pathlib import Path
from unittest.mock import Mock

import pytest

import dales_build_helpers as build_helpers
from dales_build_helpers import BuildSpec, build_dales, build_dir_for


def test_standalone_build_config_defaults_and_validation(tmp_path: Path) -> None:
    from dales_build_helpers.config import BuildConfig

    config = BuildConfig(cache_dir=tmp_path / "cache", repo_urls={"origin": tmp_path})
    assert config.cache_dir == (tmp_path / "cache").resolve()
    assert config.checkout_dir == config.cache_dir / "source"
    assert config.source_dir is None
    with pytest.raises(ValueError, match="origin"):
        BuildConfig(repo_urls={})
    with pytest.raises(ValueError, match="positive"):
        BuildConfig(jobs=0)


@pytest.fixture
def local_source(tmp_path):
    source_dir = tmp_path / "source"
    (source_dir / "src").mkdir(parents=True)
    (source_dir / "CMakeLists.txt").write_text("project(dales)\n")
    (source_dir / "src" / "moduser.f90").write_text("original\n")
    return source_dir


def test_local_source_validation_and_cache(local_source, tmp_path):
    spec = BuildSpec(source_dir=local_source, precision="sp")
    assert spec.source_dir == local_source.resolve()
    assert spec.precision == "SP"
    assert build_dir_for(spec) != build_dir_for(BuildSpec(source_dir=local_source))
    other_source = tmp_path / "other"
    other_source.mkdir()
    (other_source / "CMakeLists.txt").touch()
    assert build_dir_for(spec) != build_dir_for(
        BuildSpec(source_dir=other_source, precision="SP")
    )
    with pytest.raises(ValueError, match="CMakeLists.txt"):
        BuildSpec(source_dir=tmp_path / "missing")


def test_local_build_skips_git_and_rebuilds(local_source, tmp_path, monkeypatch):
    git = Mock(side_effect=AssertionError("Local builds must not call Git"))
    monkeypatch.setattr(build_helpers, "run_git", git)
    commands = Mock()
    monkeypatch.setattr(build_helpers.subprocess, "run", commands)
    build_dir = tmp_path / "build"
    (build_dir / "bin").mkdir(parents=True)
    executable = build_dir / "bin" / "dales"
    executable.touch()
    spec = BuildSpec(source_dir=local_source)
    for _ in range(2):
        assert build_dales(spec, build_dir) == executable
    assert commands.call_count == 4
    configure_command = commands.call_args_list[0].args[0]
    assert configure_command[:3] == [
        build_helpers._find_cmake(),
        "-S",
        str(local_source.resolve()),
    ]
    assert "-DENABLE_FP32_FIELDS=FALSE" in configure_command
    metadata = build_helpers.read_build_metadata(build_dir)
    assert metadata["source_dir"] == str(local_source.resolve())
    assert metadata["commit"] is None
    git.assert_not_called()


def test_cached_build_requires_matching_metadata_and_all_artifacts(
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "dales"
    metadata = {"commit": "abc", "precision": "DP"}
    build_helpers.write_build_metadata(tmp_path, metadata)
    assert not build_helpers.cached_build_matches(tmp_path, metadata, (artifact,))
    artifact.touch()
    assert build_helpers.cached_build_matches(tmp_path, metadata, (artifact,))
    assert not build_helpers.cached_build_matches(
        tmp_path, {**metadata, "precision": "SP"}, (artifact,)
    )
    assert not build_helpers.cached_build_matches(tmp_path, None, (artifact,))


def test_variant_build_reuses_cached_artifacts_and_tracks_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dales_build_helpers import build_variant

    monkeypatch.setattr(build_helpers, "BUILD_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(build_helpers, "_check_build_tools", lambda _spec: {})
    monkeypatch.setattr(build_helpers, "_find_cmake", lambda: "/tools/cmake")
    monkeypatch.setattr(build_helpers, "resolve_revision", lambda _spec: "a" * 40)
    monkeypatch.setattr(
        build_helpers,
        "sparse_clone",
        lambda _urls, source, _revision: source,
    )
    monkeypatch.setattr(
        build_helpers,
        "run_git",
        lambda *args, **kwargs: Mock(stdout="a" * 40),
    )
    commands: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> Mock:
        commands.append(command)
        if "--build" in command:
            build_dir = Path(command[command.index("--build") + 1])
            artifact = build_dir / "libvariant.so"
            artifact.touch()
        return Mock(stdout="")

    monkeypatch.setattr(build_helpers.subprocess, "run", run)
    spec = BuildSpec(revision="origin/example", source_dir=None)
    prepared: list[Path] = []

    def prepare(source: Path, _build: Path) -> None:
        prepared.append(source)

    def artifacts(build_dir: Path) -> tuple[Path, ...]:
        return (build_dir / "libvariant.so",)

    first_commit, first_artifacts = build_variant(
        spec,
        variant="test-library",
        target="variant",
        prepare_source=prepare,
        artifacts=artifacts,
        identity={"abi": 1},
        options={"TEST_OPTION": "ON"},
    )
    second_commit, second_artifacts = build_variant(
        spec,
        variant="test-library",
        target="variant",
        prepare_source=prepare,
        artifacts=artifacts,
        identity={"abi": 1},
        options={"TEST_OPTION": "ON"},
    )
    assert first_commit == second_commit == "a" * 40
    assert first_artifacts == second_artifacts
    assert len(prepared) == 1
    assert len(commands) == 2
    other_commit, other_artifacts = build_variant(
        spec,
        variant="test-library",
        target="variant",
        prepare_source=prepare,
        artifacts=artifacts,
        identity={"abi": 1},
        options={"TEST_OPTION": "OFF"},
    )
    assert other_commit == first_commit
    assert other_artifacts != first_artifacts
    assert len(prepared) == 2
    assert len(commands) == 4


def test_cmake_resolution_uses_homebrew_fallback(tmp_path, monkeypatch):
    cmake = tmp_path / "cmake"
    cmake.write_text("#!/bin/sh\nexit 0\n")
    cmake.chmod(0o755)
    monkeypatch.setattr(
        build_helpers.shutil,
        "which",
        lambda command: str(cmake) if command == str(cmake) else None,
    )
    monkeypatch.setattr(build_helpers, "_CMAKE_FALLBACKS", (cmake,))

    assert build_helpers._find_cmake() == str(cmake)


def test_cmake_resolution_reports_missing_executable(monkeypatch):
    monkeypatch.setattr(build_helpers.shutil, "which", lambda command: None)
    monkeypatch.setattr(build_helpers, "_CMAKE_FALLBACKS", ())

    with pytest.raises(FileNotFoundError, match="CMake was not found"):
        build_helpers._find_cmake()


def test_build_preflight_reports_tools_and_stops_before_build(
    local_source, caplog, monkeypatch
):
    caplog.set_level(logging.INFO, logger=build_helpers.logger.name)
    monkeypatch.setattr(build_helpers, "_find_cmake", lambda: "/tools/cmake")
    monkeypatch.setattr(
        build_helpers.shutil,
        "which",
        lambda command: None if command == "make" else f"/tools/{command}",
    )

    with pytest.raises(FileNotFoundError, match="Make"):
        build_dales(BuildSpec(source_dir=local_source), local_source / "build")

    assert "Build tool CMake: FOUND (/tools/cmake)" in caplog.text
    assert "Build tool Make: NOT FOUND" in caplog.text
    assert "Build tool Git: NOT REQUIRED for local source" in caplog.text


@pytest.mark.parametrize("fails", [False, True])
def test_local_moduser_is_restored(local_source, tmp_path, monkeypatch, fails):
    moduser = tmp_path / "case-moduser.f90"
    moduser.write_text("case-specific\n")
    target = local_source / "src" / "moduser.f90"
    monkeypatch.setattr(build_helpers.subprocess, "run", Mock())

    def fake_make(build_dir):
        assert target.read_text() == "case-specific\n"
        if fails:
            raise subprocess.CalledProcessError(1, "make")

    monkeypatch.setattr(build_helpers, "make", fake_make)
    spec = BuildSpec(source_dir=local_source)
    if fails:
        with pytest.raises(subprocess.CalledProcessError):
            build_dales(spec, tmp_path / "build", moduser)
    else:
        build_dales(spec, tmp_path / "build", moduser)
    assert target.read_text() == "original\n"


def test_remote_build_still_clones(tmp_path, monkeypatch):
    clone = Mock()
    commands = Mock()
    monkeypatch.setattr(build_helpers, "sparse_clone", clone)
    monkeypatch.setattr(build_helpers.subprocess, "run", commands)
    spec = BuildSpec(source_dir=None)
    build_helpers.prepare_build_dir(tmp_path / "build", spec)
    clone.assert_called_once_with(
        build_helpers.REPO_URLS, build_helpers.REPO_DIR, spec.revision
    )
    assert commands.call_args.args[0][:3] == [
        build_helpers._find_cmake(),
        "-S",
        str(build_helpers.REPO_DIR),
    ]


def test_path_repo_url_resolves_and_clones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_repo = tmp_path / "local-repo"
    local_repo.mkdir()
    repo_urls = {"origin": local_repo}
    monkeypatch.setattr(build_helpers, "REPO_URLS", repo_urls)
    revision_git = Mock(return_value=Mock(stdout=f"{'a' * 40}\trefs/heads/main\n"))
    monkeypatch.setattr(build_helpers, "run_git", revision_git)

    spec = BuildSpec(revision="origin/main", source_dir=None)
    assert build_helpers.resolve_revision(spec) == "a" * 40
    revision_git.assert_called_once_with(
        "ls-remote",
        "--exit-code",
        str(local_repo.resolve()),
        "refs/heads/main",
        capture_output=True,
    )

    clone_git = Mock(return_value=Mock(stdout=""))
    monkeypatch.setattr(build_helpers, "run_git", clone_git)
    monkeypatch.setattr(build_helpers, "prepare_submodules", Mock())
    monkeypatch.setattr(build_helpers, "patch_cmake_git_dependencies", Mock())
    build_helpers.sparse_clone(repo_urls, tmp_path / "clone", "main")
    assert clone_git.call_args_list[0].args[6] == str(local_repo.resolve())
