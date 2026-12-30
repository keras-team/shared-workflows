"""Script to create (and optionally install) a `.whl` archive.

Usage:

1. Create a `.whl` file in `dist/`:

```
python3 pip_build.py
```

2. Also install the new package immediately after:

```
python3 pip_build.py --install
```

3. Create a nightly build:

```
python3 pip_build.py --nightly
```
"""

import argparse
import datetime
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib


DIST_DIRECTORY = "dist"
TO_COPY = ["pyproject.toml", "README.md", "LICENSE"]
VERSION_RE = re.compile(
    r'^__version__\s*=\s*(["\'])([^"\']+)\1(?=\s*(?:#.*)?$)',
    flags=re.MULTILINE,
)


def version_file_path(base_path, package_name):
    """Locate the Python source file defining `__version__`.

    Checks `{package_name}/src/version.py` first, then falls back to
    `{package_name}/__init__.py`.

    Args:
        base_path: Directory containing the package folder.
        package_name: Python package directory name.

    Returns:
        Path to the version file.
    """
    version_py = base_path / package_name / "src" / "version.py"
    if not version_py.exists():
        version_py = base_path / package_name / "__init__.py"
    return version_py


def read_package_name(root_path):
    """Retrieve the normalized package name from `pyproject.toml`.

    Parses `pyproject.toml` in `root_path` to obtain `project.name` and
    derives the normalized package name (lowercase with runs of `-`, `_`,
    and `.` collapsed to `_`).

    Args:
        root_path: Directory in which to find `pyproject.toml`.

    Returns:
        The normalized package name string.

    Raises:
        ValueError: If `[project]` or `project.name` is missing in
            `pyproject.toml`.
    """
    pyproject_path = root_path / "pyproject.toml"
    with pyproject_path.open("rb") as f:
        doc = tomllib.load(f)
    project = doc.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"Missing `[project]` table in {pyproject_path}")
    project_name = project.get("name")
    if not isinstance(project_name, str) or not project_name:
        raise ValueError(f"Missing `project.name` in {pyproject_path}")
    return re.sub(r"[-_.]+", "_", project_name).lower()


def read_version(root_path, package_name):
    """Read the package `__version__` string from source.

    Reads `__version__` from `{package_name}/src/version.py` if present,
    falling back to `{package_name}/__init__.py`.

    Args:
        root_path: Directory containing the package folder.
        package_name: Python package directory name.

    Returns:
        The package version string.

    Raises:
        ValueError: If the version file does not contain exactly one
            `__version__` assignment.
    """
    version_py = version_file_path(root_path, package_name)
    version_str = version_py.read_text()
    matches = list(VERSION_RE.finditer(version_str))
    if len(matches) != 1:
        raise ValueError(
            f"Expected one `__version__` assignment in {version_py}, "
            f"found {len(matches)}"
        )
    return matches[0].group(2)


def rewrite_dependency_for_nightly(req, name_pattern):
    """Rewrite a dependency string for a nightly build if its name matches.

    Matches dependencies whose package name fits `name_pattern` (skipping names
    that already end with `-nightly`), appends `-nightly` to the package name,
    and appends `.dev0` to any `~=` or `>=` version specifier so nightly
    versions satisfy it. If no version specifier is present, `.dev0` is not
    added.

    Args:
        req: Dependency requirement string from `pyproject.toml`.
        name_pattern: Regex matching the target distribution name(s).

    Returns:
        The rewritten dependency string, or `req` unchanged if it does not
        match `name_pattern` or already ends with `-nightly`.

    Raises:
        ValueError: If `req` matches `name_pattern` but has an unsupported
            version specifier or syntax.
    """
    name_match = re.match(
        rf"^\s*(?P<name>{name_pattern})(?![a-z0-9._-])",
        req,
        flags=re.IGNORECASE,
    )
    if not name_match:
        return req
    name = name_match.group("name")
    if name.lower().endswith("-nightly"):
        return req

    rest_match = re.match(
        r"^(?P<extras>\s*\[[^\]]*\])?"
        r"(?:(?P<spec>\s*(?:~=|>=)\s*[0-9]+(?:\.[0-9]+)+)(?:\.dev[0-9]+)?)?"
        r"(?P<marker>\s*;\s*\S.*)?"
        r"\s*\Z",
        req[name_match.end() :],
        flags=re.IGNORECASE,
    )
    if not rest_match:
        raise ValueError(f"Could not rewrite `{req}` dependency for nightly")

    extras = rest_match.group("extras") or ""
    spec = rest_match.group("spec")
    spec = f"{spec}.dev0" if spec else ""
    marker = rest_match.group("marker") or ""
    return f"{name}-nightly{extras}{spec}{marker}"


def update_pyproject_and_version_for_nightly(build_path, package_name, version):
    """Rewrite `pyproject.toml` and version file for a nightly build.

    Appends a UTC `.devYYYYMMDDHHMM` suffix to the base semantic version,
    updates `pyproject.toml` to rename the distribution to `*-nightly`, rewrites
    `keras` dependencies and `keras-*` optional dependencies to their nightly
    equivalents, and updates `__version__` in the package source.

    Args:
        build_path: Path to the temporary build directory.
        package_name: Python package name.
        version: Original version string.

    Returns:
        The updated nightly version string.

    Raises:
        ValueError: If `version` does not start with `MAJOR.MINOR.PATCH`, if
            `[project]` or `project.name` is missing in `pyproject.toml`, if a
            `keras` or `keras-*` dependency cannot be rewritten, or if
            replacing `__version__` in the source file fails.
    """
    import tomlkit

    # Strip any suffix such as `.dev0` before adding the nightly suffix.
    version_match = re.match(r"^([0-9]+\.[0-9]+\.[0-9]+)", version)
    if not version_match:
        raise ValueError(
            f"Version `{version}` does not start with `MAJOR.MINOR.PATCH`"
        )
    date = datetime.datetime.now(datetime.timezone.utc)
    version = f"{version_match.group(1)}.dev{date:%Y%m%d%H%M}"

    # Update `name` and point every `keras-*` extra in
    # `[project.optional-dependencies]` at its nightly package, with a
    # `.dev0` specifier so that nightly versions satisfy it.
    pyproject_path = build_path / "pyproject.toml"
    doc = tomlkit.parse(pyproject_path.read_text())
    project = doc.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"Missing `[project]` table in {pyproject_path}")
    project_name = project.get("name")
    if not isinstance(project_name, str) or not project_name:
        raise ValueError(f"Missing `project.name` in {pyproject_path}")
    project["name"] = f"{project_name}-nightly"

    # A dependency on `keras` is changed to a dependency on `keras-nightly`.
    deps = project.get("dependencies")
    if deps is not None:
        for i, dep in enumerate(deps):
            deps[i] = rewrite_dependency_for_nightly(dep, r"keras")

    # An optional dependency on a pluggable backend `keras-<backend>` is changed
    # to `keras-<backend>-nightly`.
    optional_deps = project.get("optional-dependencies")
    if optional_deps is not None:
        for reqs in optional_deps.values():
            for i, req in enumerate(reqs):
                reqs[i] = rewrite_dependency_for_nightly(
                    req, r"keras-[a-z0-9._-]+"
                )

    pyproject_path.write_text(tomlkit.dumps(doc))

    # Update the __version__ string.
    version_py = version_file_path(build_path, package_name)
    version_str = version_py.read_text()
    version_str, count = VERSION_RE.subn(
        f'__version__ = "{version}"', version_str
    )
    if count != 1:
        raise ValueError(
            f"Expected one `__version__` assignment in {version_py}, "
            f"found {count}"
        )
    version_py.write_text(version_str)
    return version


def ignore_files(path, filenames):
    """Filter out test files and directories for `shutil.copytree`.

    Args:
        path: Directory path currently being visited by `shutil.copytree`.
        filenames: List of file and directory names within `path`.

    Returns:
        List of entry names to exclude from copying: `__pycache__` folders,
        `.pyc` files and all testing related files and folders.
    """
    return [
        f
        for f in filenames
        if f.endswith((".pyc", "_test.py", "test_utils.py", "_test_base.py"))
        or f in ("testing", "__pycache__")
    ]


def copy_source_to_build_directory(root_path, build_path, package_name):
    """Copy package sources and build metadata files to the build directory.

    Copies the package directory while excluding test files via `ignore_files`,
    along with the top-level files listed in `TO_COPY`.

    Args:
        root_path: Path to the repository root directory.
        build_path: Path to the temporary build directory.
        package_name: Importable Python package directory name.
    """
    # Copy package sources and metadata files to the build directory.
    shutil.copytree(
        root_path / package_name,
        build_path / package_name,
        ignore=ignore_files,
    )
    for fname in TO_COPY:
        shutil.copy(root_path / fname, build_path / fname)


def build_wheel(build_path, dist_path, package_name, version, is_nightly):
    """Build distribution archives and copy them to `dist_path`.

    Runs `python -m build` (via `sys.executable`) inside `build_path`, verifies
    that the expected `.tar.gz` and `.whl` artifacts exist, and copies both
    into `dist_path`.

    Args:
        build_path: Path to the temporary build directory.
        dist_path: Destination directory for built distribution files.
        package_name: Importable Python package name.
        version: Package version string used in the distribution filenames.
        is_nightly: Whether the package is a nightly build (appends `_nightly`
            to the distribution name).

    Returns:
        Path to the generated `.whl` file in `dist_path`.

    Raises:
        ValueError: If the expected `.tar.gz` or `.whl` artifact is not found
            in `build_path / DIST_DIRECTORY`.
    """
    # Build the package
    subprocess.run([sys.executable, "-m", "build"], cwd=build_path, check=True)

    # Verify the expected artifacts exist
    if is_nightly:
        package_name = f"{package_name}_nightly"
    tar_gz_name = f"{package_name}-{version}.tar.gz"
    wheel_name = f"{package_name}-{version}-py3-none-any.whl"
    build_dist_path = build_path / DIST_DIRECTORY
    tar_gz_src_path = build_dist_path / tar_gz_name
    wheel_src_path = build_dist_path / wheel_name

    missing = [
        name
        for name, path in (
            (tar_gz_name, tar_gz_src_path),
            (wheel_name, wheel_src_path),
        )
        if not path.exists()
    ]
    if missing:
        found = (
            sorted(p.name for p in build_dist_path.iterdir())
            if build_dist_path.exists()
            else []
        )
        raise ValueError(
            f"Could not find expected build artifact(s) {missing} in "
            f"{build_dist_path}; found: {found}"
        )

    # Save the dist files generated by the build process
    dist_path.mkdir(parents=True, exist_ok=True)
    shutil.copy2(tar_gz_src_path, dist_path)
    shutil.copy2(wheel_src_path, dist_path)

    # Return the final wheel path
    wheel_dest_path = dist_path / wheel_name
    print(f"Build successful. Wheel file available at {wheel_dest_path}")
    return wheel_dest_path


def build(root_path, package_name, version, is_nightly=False):
    """Build a wheel package in an isolated temporary directory.

    Creates a temporary build directory, copies package sources into it,
    optionally applies nightly version and metadata rewrites, builds the
    `.tar.gz` and `.whl` archives into `dist/`, and cleans up the temporary
    directory.

    Args:
        root_path: Path to the repository root directory.
        package_name: Python package name.
        version: Package version string.
        is_nightly: Whether to produce a nightly build. Defaults to `False`.

    Returns:
        Path to the generated `.whl` file.

    Raises:
        ValueError: If a nightly rewrite fails, or if the expected `.tar.gz` or
            `.whl` archive is missing.
    """
    with tempfile.TemporaryDirectory() as tmp_dir_str:
        build_path = pathlib.Path(tmp_dir_str)
        copy_source_to_build_directory(root_path, build_path, package_name)
        if is_nightly:
            version = update_pyproject_and_version_for_nightly(
                build_path, package_name, version
            )
        dist_path = root_path / DIST_DIRECTORY
        return build_wheel(
            build_path, dist_path, package_name, version, is_nightly
        )


def install_wheel(wheel_fpath):
    """Install a wheel file using `pip` without installing dependencies.

    Forces reinstallation so the newly built wheel replaces any existing
    installation of the same version.

    Args:
        wheel_fpath: Path to the `.whl` file to install.
    """
    print(f"Installing wheel file: {wheel_fpath}")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            wheel_fpath,
            "--force-reinstall",
            "--no-dependencies",
        ],
        check=True,
    )


def main():
    """Parse CLI arguments, build the wheel, and optionally install it."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--install",
        action="store_true",
        help="Whether to install the generated wheel file.",
    )
    parser.add_argument(
        "--nightly",
        action="store_true",
        help="Whether to generate nightly wheel file.",
    )
    args = parser.parse_args()

    root_path = pathlib.Path(".").resolve()
    package_name = read_package_name(root_path)
    version = read_version(root_path, package_name)
    wheel_path = build(root_path, package_name, version, args.nightly)
    if args.install:
        install_wheel(wheel_path)


if __name__ == "__main__":
    main()
