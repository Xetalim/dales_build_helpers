# DALES Build Helpers

A standalone, dependency-free Python package for cached DALES builds. It only imports the Python standard library at runtime and does not depend on the DALES test framework.

Install locally:

```sh
python -m pip install -e "."
```

Install test dependencies and run the package suite:

```sh
python -m pip install -e ".[test]"
python -m pytest
```

Build the source and wheel distributions:

```sh
python -m pip install build
python -m build
```

Get a cached executable:

```python
from dales_build_helpers import BuildSpec, build_dales

executable = build_dales(BuildSpec(revision="origin/dev", precision="DP", source_dir=None))
print(executable)
```

The return value is a `pathlib.Path` to `bin/dales`. Git, CMake, Make, a Fortran/MPI toolchain, and DALES dependencies are required. The default origin is `https://github.com/dalesteam/dales.git`; the default cache is `$XDG_CACHE_HOME/dales-builds` or `~/.cache/dales-builds`. Remote branches are resolved to a commit before an executable is reused. Matching precision and case-specific `moduser.f90` are also required for a cache hit.

Configure repositories, checkout, and cache directories for your environment:

```python
from pathlib import Path
from dales_build_helpers import BuildConfig, BuildSpec, build_dales, configure

configure(BuildConfig(
    cache_dir=Path("/path/to/dales_builds"),
    checkout_dir=Path("/path/to/dales_source"),
    repo_urls={"origin": "https://github.com/dalesteam/dales.git", "local": Path("/path/to/dales")},
    jobs=8,
))
executable = build_dales(BuildSpec(revision="local/my-branch", precision="DP", source_dir=None))
```

`configure` changes defaults for subsequent calls in the current Python process. To build a working source tree, pass `source_dir=Path("/path/to/dales")` to `BuildSpec`; local builds run CMake and Make each time so uncommitted changes are incorporated, with incremental compilation handled by the build tool. The caller's local `moduser.f90` is restored after case-specific builds.