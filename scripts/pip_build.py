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

import tomlkit


BUILD_DIRECTORY = "tmp_build_dir"
DIST_DIRECTORY = "dist"
TO_COPY = ["pyproject.toml", "README.md"]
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


def read_name_and_version(root_path):
    """Retrieve current project name, package name, and version.

    Parses `pyproject.toml` in the passed directory to obtain the project name,
    derives the normalized package name (lowercase with runs of `-`, `_`, and
    `.` collapsed to `_`), and reads `__version__` from `src/version.py` or
    `__init__.py`.

    Args:
        root_path: Directory in which to find `pyproject.toml`.

    Returns:
        Tuple of `(project_name, package_name, version)` strings.

    Raises:
        ValueError: If `[project]` or `project.name` is missing in
            `pyproject.toml`, or if `__version__` is not found in the version
            file.
    """
    pyproject_path = root_path / "pyproject.toml"
    doc = tomlkit.parse(pyproject_path.read_text())
    project = doc.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"Missing `[project]` table in {pyproject_path}")
    project_name = project.get("name")
    if not isinstance(project_name, str) or not project_name:
        raise ValueError(f"Missing `project.name` in {pyproject_path}")
    package_name = re.sub(r"[-_.]+", "_", project_name).lower()

    version_py = version_file_path(root_path, package_name)
    version_str = version_py.read_text()
    version_match = VERSION_RE.search(version_str)
    if not version_match:
        raise ValueError(f"`__version__` not found in {version_py}")
    version = version_match.group(2)

    return project_name, package_name, version


def update_pyproject_and_version_for_nightly(
    build_path, project_name, package_name, version
):
    """Rewrite `pyproject.toml` and version file for a nightly build.

    Appends a UTC `.devYYYYMMDDHH` suffix to the base semantic version,
    updates `pyproject.toml` to rename the distribution to
    `{project_name}-nightly`, rewrites `keras` dependencies and `keras-*`
    optional dependencies to their nightly equivalents, and updates
    `__version__` in the package source.

    Args:
        build_path: Path to the temporary build directory.
        project_name: name from `pyproject.toml`.
        package_name: Python package name.
        version: original version string.

    Returns:
        The updated nightly version string.

    Raises:
        ValueError: If `version` does not start with `MAJOR.MINOR.PATCH`, if
            `[project]` is missing in `pyproject.toml`, if a `keras-*` optional
            dependency cannot be rewritten, or if replacing `__version__` in
            the source file fails.
    """
    # Strip any suffix such as `.dev0` before adding the nightly suffix.
    version_match = re.match(r"^([0-9]+\.[0-9]+\.[0-9]+)", version)
    if not version_match:
        raise ValueError(
            f"Version `{version}` does not start with `MAJOR.MINOR.PATCH`"
        )
    date = datetime.datetime.now(datetime.timezone.utc)
    version = f"{version_match.group(1)}.dev{date:%Y%m%d%H}"

    # Update `name` and point every `keras-*` extra in
    # `[project.optional-dependencies]` at its nightly package, with a
    # `.dev0` specifier so that nightly versions satisfy it.
    pyproject_path = build_path / "pyproject.toml"
    doc = tomlkit.parse(pyproject_path.read_text())
    project = doc.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"Missing `[project]` table in {pyproject_path}")
    project["name"] = f"{project_name}-nightly"

    # A dependency on `keras` is changed to a dependency on `keras-nightly`.
    deps = project.get("dependencies")
    if deps is not None:
        for i, dep in enumerate(deps):
            deps[i] = re.sub(
                r"^\s*keras(?![a-z0-9._-])",
                "keras-nightly",
                dep,
                flags=re.IGNORECASE,
            )

    # An optional dependency on a pluggable backend `keras-<backend>` is changed
    # to `keras-<backend>-nightly`.
    optional_deps = project.get("optional-dependencies")
    if optional_deps is not None:
        for reqs in optional_deps.values():
            for i, req in enumerate(reqs):
                match = re.match(
                    r"^\s*(?P<name>keras-[a-z0-9._-]+)"
                    r"(?:(?P<extras>\s*\[[^\]]*\])?"
                    r"(?P<spec>\s*~=\s*[0-9]+\.[0-9]+\.[0-9]+)"
                    r"(?:\.dev[0-9]+)?"
                    r"(?P<marker>\s*;\s*\S.*)?\s*\Z)?",
                    req,
                    flags=re.IGNORECASE,
                )
                if not match:
                    continue
                name = match.group("name")
                if name.lower().endswith("-nightly"):
                    continue
                spec = match.group("spec")
                if not spec:
                    raise ValueError(
                        f"Could not rewrite `{req}` extra for nightly"
                    )
                extras = match.group("extras") or ""
                marker = match.group("marker") or ""
                reqs[i] = f"{name}-nightly{extras}{spec}.dev0{marker}"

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
        List of entry names to exclude from copying: all entries if `path` ends
        with `"testing"`, otherwise filenames ending with `"_test.py"`,
        `"test_utils.py"`, or `"_test_base.py"`.
    """
    return [
        f
        for f in filenames
        if f.endswith(("testing", "_test.py", "test_utils.py", "_test_base.py"))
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

    Runs `python -m build` (via `sys.executable`) inside `build_path`, copies
    generated files from the build `dist/` directory into `dist_path`, and
    verifies that the expected `.whl` file exists.

    Args:
        build_path: Path to the temporary build directory.
        dist_path: Destination directory for built distribution files.
        package_name: Importable Python package name.
        version: Package version string used in the wheel filename.
        is_nightly: Whether the package is a nightly build (appends `_nightly`
            to the wheel's distribution name).

    Returns:
        Path to the generated `.whl` file in `dist_path`.

    Raises:
        ValueError: If the expected `.whl` file is not found in `dist_path`.
    """
    # Build the package
    subprocess.run([sys.executable, "-m", "build"], cwd=build_path, check=True)

    # Save the dist files generated by the build process
    dist_path.mkdir(parents=True, exist_ok=True)
    for fpath in (build_path / DIST_DIRECTORY).glob("*.*"):
        shutil.copy(fpath, dist_path)

    # Check for the expected .whl file path
    if is_nightly:
        package_name = f"{package_name}_nightly"
    wheel_path = dist_path / f"{package_name}-{version}-py3-none-any.whl"
    if not wheel_path.exists():
        raise ValueError(f"Could not find whl {wheel_path}")
    print(f"Build successful. Wheel file available at {wheel_path}")
    return wheel_path


def build(root_path, project_name, package_name, version, is_nightly=False):
    """Build a wheel package in an isolated temporary directory.

    Creates a temporary build directory under `root_path`, copies package
    sources into it, optionally applies nightly version and metadata rewrites,
    builds the wheel into `dist/`, and cleans up the temporary directory.

    Args:
        root_path: Path to the repository root directory.
        project_name: Distribution name from `pyproject.toml`.
        package_name: Python package name.
        version: Package version string.
        is_nightly: Whether to produce a nightly build. Defaults to `False`.

    Returns:
        Path to the generated `.whl` file.

    Raises:
        ValueError: If the temporary build directory already exists, if a
            nightly rewrite fails, or if the expected `.whl` file is missing.
    """
    build_path = root_path / BUILD_DIRECTORY
    dist_path = root_path / DIST_DIRECTORY

    if build_path.exists():
        raise ValueError(f"Directory already exists: {build_path}")

    build_path_created = False
    try:
        build_path.mkdir()
        build_path_created = True

        copy_source_to_build_directory(root_path, build_path, package_name)
        if is_nightly:
            version = update_pyproject_and_version_for_nightly(
                build_path, project_name, package_name, version
            )
        return build_wheel(
            build_path, dist_path, package_name, version, is_nightly
        )
    finally:
        # Clean up: remove the build directory (no longer needed)
        if build_path_created and build_path.exists():
            shutil.rmtree(build_path)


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
    project_name, package_name, version = read_name_and_version(root_path)
    wheel_path = build(
        root_path, project_name, package_name, version, args.nightly
    )
    if args.install:
        install_wheel(wheel_path)


if __name__ == "__main__":
    main()
