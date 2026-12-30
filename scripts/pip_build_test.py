"""Unit tests for `pip_build.py`."""

import datetime
import pathlib
import re
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pip_build


def _patch_utc_now(fixed_utc):
    """Patch `pip_build.datetime` without mutating the stdlib module."""
    fake_dt_cls = mock.MagicMock()
    fake_dt_cls.now.return_value = fixed_utc
    fake_dt_module = mock.MagicMock(
        datetime=fake_dt_cls, timezone=datetime.timezone
    )
    return mock.patch.object(pip_build, "datetime", fake_dt_module)


def _make_package_tree(
    root,
    project_name="keras-example",
    version="1.2.3",
    use_src_version=False,
    dependencies=None,
    optional_dependencies=None,
    version_line=None,
):
    """Create a minimal package directory tree for testing."""
    lines = ["[project]", f'name = "{project_name}"']
    if dependencies is not None:
        deps_str = ", ".join(f'"{d}"' for d in dependencies)
        lines.append(f"dependencies = [{deps_str}]")
    if optional_dependencies is not None:
        lines.append("")
        lines.append("[project.optional-dependencies]")
        for extra, reqs in optional_dependencies.items():
            reqs_str = ", ".join(f'"{r}"' for r in reqs)
            lines.append(f"{extra} = [{reqs_str}]")
    (root / "pyproject.toml").write_text("\n".join(lines) + "\n")
    (root / "README.md").write_text("# Example\n")
    (root / "LICENSE").write_text("Apache-2.0\n")

    package_name = project_name.replace("-", "_").replace(".", "_").lower()
    pkg_dir = root / package_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    if version_line is None:
        version_line = f'__version__ = "{version}"\n'
    if use_src_version:
        (pkg_dir / "__init__.py").write_text("")
        (pkg_dir / "src").mkdir(exist_ok=True)
        (pkg_dir / "src" / "version.py").write_text(version_line)
    else:
        (pkg_dir / "__init__.py").write_text(version_line)
    return package_name


class TestVersionFilePath(unittest.TestCase):
    def test_prefers_src_version_py(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pkg = _make_package_tree(root, use_src_version=True)
            self.assertEqual(
                pip_build.version_file_path(root, pkg),
                root / pkg / "src" / "version.py",
            )

    def test_falls_back_to_init_py(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pkg = _make_package_tree(root, use_src_version=False)
            self.assertEqual(
                pip_build.version_file_path(root, pkg),
                root / pkg / "__init__.py",
            )


class TestReadPackageName(unittest.TestCase):
    def test_normalizes_project_name(self):
        cases = [
            ("keras", "keras"),
            ("keras-hub", "keras_hub"),
            ("Keras-Torch", "keras_torch"),
            ("Keras.Foo--Bar__Baz", "keras_foo_bar_baz"),
        ]
        for project_name, expected in cases:
            with self.subTest(project_name=project_name):
                with tempfile.TemporaryDirectory() as tmp:
                    root = pathlib.Path(tmp)
                    (root / "pyproject.toml").write_text(
                        f'[project]\nname = "{project_name}"\n'
                    )
                    self.assertEqual(
                        pip_build.read_package_name(root), expected
                    )

    def test_does_not_require_tomlkit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "pyproject.toml").write_text('[project]\nname = "keras"\n')
            with mock.patch.dict(sys.modules, {"tomlkit": None}):
                self.assertEqual(pip_build.read_package_name(root), "keras")

    def test_invalid_pyproject_raises(self):
        cases = [
            ("", "Missing `[project]` table"),
            ('project = "not-a-table"\n', "Missing `[project]` table"),
            ("[project]\n", "Missing `project.name`"),
            ('[project]\nname = ""\n', "Missing `project.name`"),
            ("[project]\nname = 123\n", "Missing `project.name`"),
        ]
        for content, expected_msg in cases:
            with self.subTest(content=content):
                with tempfile.TemporaryDirectory() as tmp:
                    root = pathlib.Path(tmp)
                    (root / "pyproject.toml").write_text(content)
                    with self.assertRaisesRegex(
                        ValueError, re.escape(expected_msg)
                    ):
                        pip_build.read_package_name(root)


class TestReadVersion(unittest.TestCase):
    def test_reads_from_src_version_py(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pkg = _make_package_tree(
                root, version="3.12.0.dev0", use_src_version=True
            )
            self.assertEqual(pip_build.read_version(root, pkg), "3.12.0.dev0")

    def test_reads_single_quotes_and_inline_comment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pkg = _make_package_tree(
                root,
                version_line=(
                    'def f():\n    __version__ = "ignored"\n'
                    "__version__='2.4.6'  # noqa\n"
                ),
            )
            self.assertEqual(pip_build.read_version(root, pkg), "2.4.6")

    def test_zero_or_multiple_assignments_raise(self):
        cases = [
            ("", "found 0"),
            ('__version__ = "1.2.3" + ".dev0"\n', "found 0"),
            ('__version__ = "1.0.0"\n__version__ = "2.0.0"\n', "found 2"),
        ]
        for content, expected_msg in cases:
            with self.subTest(content=content):
                with tempfile.TemporaryDirectory() as tmp:
                    root = pathlib.Path(tmp)
                    pkg = _make_package_tree(root, version_line=content)
                    with self.assertRaisesRegex(ValueError, expected_msg):
                        pip_build.read_version(root, pkg)


class TestRewriteDependencyForNightly(unittest.TestCase):
    def test_keras_dependency_rewrites(self):
        cases = [
            ("keras", "keras-nightly"),
            ("  keras  ", "keras-nightly"),
            ("keras[torch]", "keras-nightly[torch]"),
            (
                "keras; python_version >= '3.10'",
                "keras-nightly; python_version >= '3.10'",
            ),
            ("keras>=3.0.0", "keras-nightly>=3.0.0.dev0"),
            ("keras>=3.0", "keras-nightly>=3.0.dev0"),
            ("keras~=3.12.0", "keras-nightly~=3.12.0.dev0"),
            ("keras~=3.12.0.dev0", "keras-nightly~=3.12.0.dev0"),
            ("Keras >= 3.12.0.DEV5", "Keras-nightly >= 3.12.0.dev0"),
            (
                " keras[torch] >= 3.0.0 ; sys_platform == 'linux'",
                "keras-nightly[torch] >= 3.0.0.dev0 ; sys_platform == 'linux'",
            ),
            # Unrelated or already-nightly packages stay unchanged.
            ("keras-hub>=0.1.0", "keras-hub>=0.1.0"),
            ("keras-nightly>=3.0.0", "keras-nightly>=3.0.0"),
            ("numpy>=1.20", "numpy>=1.20"),
        ]
        for req, expected in cases:
            with self.subTest(req=req):
                self.assertEqual(
                    pip_build.rewrite_dependency_for_nightly(req, r"keras"),
                    expected,
                )

    def test_keras_backend_optional_dependency_rewrites(self):
        pattern = r"keras-[a-z0-9._-]+"
        cases = [
            ("keras-torch", "keras-torch-nightly"),
            ("keras-torch[cuda]", "keras-torch-nightly[cuda]"),
            (
                "keras-torch; python_version < '3.13'",
                "keras-torch-nightly; python_version < '3.13'",
            ),
            ("keras-torch~=0.1.0", "keras-torch-nightly~=0.1.0.dev0"),
            ("keras-torch~=0.1.0.dev0", "keras-torch-nightly~=0.1.0.dev0"),
            ("keras-torch ~= 0.1.0", "keras-torch-nightly ~= 0.1.0.dev0"),
            ("keras-torch >= 0.1.0", "keras-torch-nightly >= 0.1.0.dev0"),
            (
                "keras-torch[cuda]~=0.1.0",
                "keras-torch-nightly[cuda]~=0.1.0.dev0",
            ),
            (
                "keras-torch [cuda, cpu] ~= 0.1.0 ; python_version < '3.13'",
                "keras-torch-nightly [cuda, cpu] ~= 0.1.0.dev0"
                " ; python_version < '3.13'",
            ),
            (
                "Keras-Torch[cuda] ~= 0.1.0.DEV5; sys_platform == 'linux'",
                "Keras-Torch-nightly[cuda] ~= 0.1.0.dev0;"
                " sys_platform == 'linux'",
            ),
            ("keras-foo.bar~=1.2.3", "keras-foo.bar-nightly~=1.2.3.dev0"),
            ("  keras-jax~=0.2.0  ", "keras-jax-nightly~=0.2.0.dev0"),
            # Already nightly or non-matching stay unchanged.
            (
                "keras-torch-nightly~=0.1.0.dev0",
                "keras-torch-nightly~=0.1.0.dev0",
            ),
            (
                "Keras-Torch-Nightly~=0.1.0.dev0",
                "Keras-Torch-Nightly~=0.1.0.dev0",
            ),
            ("keras>=3.0.0", "keras>=3.0.0"),
            ("numpy>=1.20", "numpy>=1.20"),
        ]
        for req, expected in cases:
            with self.subTest(req=req):
                self.assertEqual(
                    pip_build.rewrite_dependency_for_nightly(req, pattern),
                    expected,
                )

    def test_unsupported_specifiers_raise(self):
        cases = [
            (r"keras", "keras==3.12.0"),
            (r"keras", "keras<4.0.0"),
            (r"keras", "keras>=3.0.0,<4.0.0"),
            (r"keras", "keras~=3"),
            (r"keras", "keras; "),
            (r"keras-[a-z0-9._-]+", "keras-torch==0.1.0"),
            (r"keras-[a-z0-9._-]+", "keras-torch~=0.1.0,<0.2.0"),
            (r"keras-[a-z0-9._-]+", "keras-torch~=0.1.0; "),
            (r"keras-[a-z0-9._-]+", "keras-torch[a][b]~=0.1.0"),
        ]
        for pattern, req in cases:
            with self.subTest(pattern=pattern, req=req):
                with self.assertRaises(ValueError):
                    pip_build.rewrite_dependency_for_nightly(req, pattern)


class TestUpdatePyprojectAndVersionForNightly(unittest.TestCase):
    def test_rewrites_pyproject_and_version_file(self):
        fixed_utc = datetime.datetime(
            2026, 5, 6, 7, 8, tzinfo=datetime.timezone.utc
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pkg = _make_package_tree(
                root,
                project_name="keras-example",
                use_src_version=True,
                dependencies=["keras>=3.10.0", "numpy>=1.20"],
                optional_dependencies={
                    "torch": ["keras-torch~=0.1.0", "torch>=2.0"],
                },
                version_line='__version__ = "1.2.3.dev0"  # keep\n',
            )
            with _patch_utc_now(fixed_utc) as mock_dt_mod:
                new_version = (
                    pip_build.update_pyproject_and_version_for_nightly(
                        root, pkg, "1.2.3.dev0"
                    )
                )
                mock_dt_mod.datetime.now.assert_called_once_with(
                    datetime.timezone.utc
                )

            self.assertEqual(new_version, "1.2.3.dev202605060708")

            with (root / "pyproject.toml").open("rb") as f:
                doc = tomllib.load(f)
            self.assertEqual(doc["project"]["name"], "keras-example-nightly")
            self.assertEqual(
                doc["project"]["dependencies"],
                ["keras-nightly>=3.10.0.dev0", "numpy>=1.20"],
            )
            self.assertEqual(
                doc["project"]["optional-dependencies"]["torch"],
                ["keras-torch-nightly~=0.1.0.dev0", "torch>=2.0"],
            )
            version_text = (root / pkg / "src" / "version.py").read_text()
            self.assertEqual(
                version_text,
                '__version__ = "1.2.3.dev202605060708"  # keep\n',
            )

    def test_works_without_dependencies_tables(self):
        fixed_utc = datetime.datetime(
            2026, 5, 6, 7, 8, tzinfo=datetime.timezone.utc
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pkg = _make_package_tree(root, project_name="keras-min")
            with _patch_utc_now(fixed_utc):
                new_version = (
                    pip_build.update_pyproject_and_version_for_nightly(
                        root, pkg, "1.2.3"
                    )
                )
            self.assertEqual(new_version, "1.2.3.dev202605060708")

    def test_invalid_version_format_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pkg = _make_package_tree(root)
            with self.assertRaisesRegex(ValueError, "MAJOR.MINOR.PATCH"):
                pip_build.update_pyproject_and_version_for_nightly(
                    root, pkg, "1.2.dev0"
                )

    def test_missing_project_or_name_raises(self):
        cases = [
            ("", "Missing `[project]` table"),
            ("[project]\n", "Missing `project.name`"),
            ('[project]\nname = ""\n', "Missing `project.name`"),
        ]
        for content, expected_msg in cases:
            with self.subTest(content=content):
                with tempfile.TemporaryDirectory() as tmp:
                    root = pathlib.Path(tmp)
                    pkg = _make_package_tree(root)
                    (root / "pyproject.toml").write_text(content)
                    with self.assertRaisesRegex(
                        ValueError, re.escape(expected_msg)
                    ):
                        pip_build.update_pyproject_and_version_for_nightly(
                            root, pkg, "1.2.3"
                        )

    def test_invalid_version_file_assignments_raise(self):
        for content, expected_msg in [
            ("", "found 0"),
            ('__version__ = "1.0.0"\n__version__ = "1.0.0"\n', "found 2"),
        ]:
            with self.subTest(content=content):
                with tempfile.TemporaryDirectory() as tmp:
                    root = pathlib.Path(tmp)
                    pkg = _make_package_tree(root, version_line=content)
                    with self.assertRaisesRegex(
                        ValueError, re.escape(expected_msg)
                    ):
                        pip_build.update_pyproject_and_version_for_nightly(
                            root, pkg, "1.2.3"
                        )


class TestIgnoreFiles(unittest.TestCase):
    def test_filters_test_and_cache_entries(self):
        entries = [
            "module.py",
            "module_test.py",
            "test_utils.py",
            "custom_test_utils.py",
            "layer_test_base.py",
            "module.pyc",
            "testing",
            "__pycache__",
            "backtesting",
            "contesting.py",
            "test_helper.py",
        ]
        ignored = pip_build.ignore_files("/some/path", entries)
        self.assertEqual(
            ignored,
            [
                "module_test.py",
                "test_utils.py",
                "custom_test_utils.py",
                "layer_test_base.py",
                "module.pyc",
                "testing",
                "__pycache__",
            ],
        )


class TestCopySourceToBuildDirectory(unittest.TestCase):
    def test_copies_sources_metadata_and_excludes_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "repo"
            build_path = pathlib.Path(tmp) / "build"
            root.mkdir()
            build_path.mkdir()

            pkg = _make_package_tree(root, project_name="keras-demo")
            pkg_dir = root / pkg
            (pkg_dir / "core.py").write_text("x = 1\n")
            (pkg_dir / "core_test.py").write_text("assert True\n")
            (pkg_dir / "testing").mkdir()
            (pkg_dir / "testing" / "helpers.py").write_text("y = 2\n")
            (pkg_dir / "__pycache__").mkdir()
            (pkg_dir / "__pycache__" / "core.cpython-311.pyc").write_bytes(b"")
            (pkg_dir / "backtesting").mkdir()
            (pkg_dir / "backtesting" / "sim.py").write_text("z = 3\n")

            pip_build.copy_source_to_build_directory(root, build_path, pkg)

            for fname in pip_build.TO_COPY:
                self.assertTrue((build_path / fname).exists(), fname)
            self.assertTrue((build_path / pkg / "core.py").exists())
            self.assertTrue(
                (build_path / pkg / "backtesting" / "sim.py").exists()
            )
            self.assertFalse((build_path / pkg / "core_test.py").exists())
            self.assertFalse((build_path / pkg / "testing").exists())
            self.assertFalse((build_path / pkg / "__pycache__").exists())


class TestBuildWheel(unittest.TestCase):
    def test_builds_and_copies_regular_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            build_path = pathlib.Path(tmp) / "build"
            dist_path = pathlib.Path(tmp) / "nested" / "dist"
            build_path.mkdir()

            def fake_run(cmd, cwd, check):
                out_dir = cwd / "dist"
                out_dir.mkdir()
                (out_dir / "keras_demo-1.2.3.tar.gz").write_text("tar")
                (out_dir / "keras_demo-1.2.3-py3-none-any.whl").write_text(
                    "whl"
                )

            with mock.patch.object(
                pip_build.subprocess, "run", side_effect=fake_run
            ) as mock_run:
                wheel_path = pip_build.build_wheel(
                    build_path, dist_path, "keras_demo", "1.2.3", False
                )

            mock_run.assert_called_once_with(
                [sys.executable, "-m", "build"], cwd=build_path, check=True
            )
            self.assertEqual(
                wheel_path, dist_path / "keras_demo-1.2.3-py3-none-any.whl"
            )
            self.assertTrue(wheel_path.exists())
            self.assertTrue((dist_path / "keras_demo-1.2.3.tar.gz").exists())

    def test_builds_and_copies_nightly_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            build_path = pathlib.Path(tmp) / "build"
            dist_path = pathlib.Path(tmp) / "dist"
            build_path.mkdir()
            ver = "1.2.3.dev202605060708"

            def fake_run(cmd, cwd, check):
                out_dir = cwd / "dist"
                out_dir.mkdir()
                (out_dir / f"keras_demo_nightly-{ver}.tar.gz").write_text("tar")
                (
                    out_dir / f"keras_demo_nightly-{ver}-py3-none-any.whl"
                ).write_text("whl")

            with mock.patch.object(
                pip_build.subprocess, "run", side_effect=fake_run
            ):
                wheel_path = pip_build.build_wheel(
                    build_path, dist_path, "keras_demo", ver, True
                )

            self.assertEqual(
                wheel_path,
                dist_path / f"keras_demo_nightly-{ver}-py3-none-any.whl",
            )
            self.assertTrue(wheel_path.exists())

    def test_missing_artifacts_raise_with_found_listing(self):
        with tempfile.TemporaryDirectory() as tmp:
            build_path = pathlib.Path(tmp) / "build"
            dist_path = pathlib.Path(tmp) / "dist"
            (build_path / "dist").mkdir(parents=True)
            (build_path / "dist" / "unexpected.whl").write_text("")

            with mock.patch.object(pip_build.subprocess, "run"):
                with self.assertRaises(ValueError) as ctx:
                    pip_build.build_wheel(
                        build_path, dist_path, "keras_demo", "1.2.3", False
                    )

            msg = str(ctx.exception)
            self.assertIn("keras_demo-1.2.3.tar.gz", msg)
            self.assertIn("keras_demo-1.2.3-py3-none-any.whl", msg)
            self.assertIn("unexpected.whl", msg)

    def test_missing_build_dist_dir_raises_with_empty_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            build_path = pathlib.Path(tmp) / "build"
            dist_path = pathlib.Path(tmp) / "dist"
            build_path.mkdir()

            with mock.patch.object(pip_build.subprocess, "run"):
                with self.assertRaisesRegex(ValueError, r"found: \[\]"):
                    pip_build.build_wheel(
                        build_path, dist_path, "keras_demo", "1.2.3", False
                    )


class TestBuild(unittest.TestCase):
    def test_regular_build_and_temp_dir_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pkg = _make_package_tree(root, project_name="keras-demo")
            seen_build_paths = []

            def fake_build_wheel(
                build_path, dist_path, package_name, version, is_nightly
            ):
                seen_build_paths.append(build_path)
                self.assertTrue((build_path / "pyproject.toml").exists())
                self.assertEqual(dist_path, root / "dist")
                self.assertEqual(package_name, pkg)
                self.assertEqual(version, "1.2.3")
                self.assertFalse(is_nightly)
                return dist_path / f"{pkg}-{version}-py3-none-any.whl"

            with mock.patch.object(
                pip_build, "build_wheel", side_effect=fake_build_wheel
            ):
                wheel_path = pip_build.build(root, pkg, "1.2.3", False)

            self.assertEqual(
                wheel_path, root / "dist" / f"{pkg}-1.2.3-py3-none-any.whl"
            )
            self.assertEqual(len(seen_build_paths), 1)
            self.assertFalse(seen_build_paths[0].exists())

    def test_nightly_build_does_not_mutate_root_sources(self):
        fixed_utc = datetime.datetime(
            2026, 5, 6, 7, 8, tzinfo=datetime.timezone.utc
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            pkg = _make_package_tree(
                root, project_name="keras-demo", version="1.2.3"
            )
            original_pyproject = (root / "pyproject.toml").read_text()
            original_init = (root / pkg / "__init__.py").read_text()

            def fake_build_wheel(
                build_path, dist_path, package_name, version, is_nightly
            ):
                self.assertEqual(version, "1.2.3.dev202605060708")
                self.assertTrue(is_nightly)
                self.assertIn(
                    'name = "keras-demo-nightly"',
                    (build_path / "pyproject.toml").read_text(),
                )
                return dist_path / f"{pkg}_nightly-{version}-py3-none-any.whl"

            with (
                _patch_utc_now(fixed_utc),
                mock.patch.object(
                    pip_build, "build_wheel", side_effect=fake_build_wheel
                ),
            ):
                wheel_path = pip_build.build(root, pkg, "1.2.3", True)

            self.assertEqual(
                wheel_path,
                root / "dist" / f"{pkg}_nightly-1.2.3.dev202605060708"
                "-py3-none-any.whl",
            )
            self.assertEqual(
                (root / "pyproject.toml").read_text(), original_pyproject
            )
            self.assertEqual(
                (root / pkg / "__init__.py").read_text(), original_init
            )


class TestInstallWheel(unittest.TestCase):
    def test_invokes_pip_via_sys_executable(self):
        wheel = pathlib.Path("/tmp/keras-1.2.3-py3-none-any.whl")
        with mock.patch.object(pip_build.subprocess, "run") as mock_run:
            pip_build.install_wheel(wheel)

        mock_run.assert_called_once_with(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                wheel,
                "--force-reinstall",
                "--no-dependencies",
            ],
            check=True,
        )


class TestMain(unittest.TestCase):
    def test_main_without_flags(self):
        fake_wheel = pathlib.Path("/tmp/dist/pkg-1.0.0-py3-none-any.whl")
        with (
            mock.patch.object(sys, "argv", ["pip_build.py"]),
            mock.patch.object(
                pip_build, "read_package_name", return_value="pkg"
            ) as mock_pkg,
            mock.patch.object(
                pip_build, "read_version", return_value="1.0.0"
            ) as mock_ver,
            mock.patch.object(
                pip_build, "build", return_value=fake_wheel
            ) as mock_build,
            mock.patch.object(pip_build, "install_wheel") as mock_install,
        ):
            pip_build.main()

        expected_root = pathlib.Path(".").resolve()
        mock_pkg.assert_called_once_with(expected_root)
        mock_ver.assert_called_once_with(expected_root, "pkg")
        mock_build.assert_called_once_with(expected_root, "pkg", "1.0.0", False)
        mock_install.assert_not_called()

    def test_main_with_nightly_and_install(self):
        fake_wheel = pathlib.Path(
            "/tmp/dist/pkg_nightly-1.0.0.dev202605060708-py3-none-any.whl"
        )
        with (
            mock.patch.object(
                sys, "argv", ["pip_build.py", "--nightly", "--install"]
            ),
            mock.patch.object(
                pip_build, "read_package_name", return_value="pkg"
            ),
            mock.patch.object(pip_build, "read_version", return_value="1.0.0"),
            mock.patch.object(
                pip_build, "build", return_value=fake_wheel
            ) as mock_build,
            mock.patch.object(pip_build, "install_wheel") as mock_install,
        ):
            pip_build.main()

        expected_root = pathlib.Path(".").resolve()
        mock_build.assert_called_once_with(expected_root, "pkg", "1.0.0", True)
        mock_install.assert_called_once_with(fake_wheel)


if __name__ == "__main__":
    unittest.main()
