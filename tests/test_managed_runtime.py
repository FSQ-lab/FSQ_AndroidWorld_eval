"""Portable filesystem fixtures: no installed Appium, Java, SDK or device needed."""

import copy
import json
import os
from pathlib import Path
import subprocess

import pytest

from fsq_androidworld_eval import managed_runtime as mr


def _put(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


def make_managed_installation(tmp_path, monkeypatch):
    home = (tmp_path / "home").resolve()
    root = home / ".appium-connect-agent"
    root.mkdir(parents=True, mode=0o700)
    for name in ("appium", "driver-home", "records", "cache", "tmp"):
        (root / name).mkdir(mode=0o700)
    _put(root / "managed.json", json.dumps({"owner": "appium-connect-agent", "schema": 1}), 0o600)
    _put(root / "records" / "installation.json", json.dumps({"schema": 1, "state": "complete", "operation_id": "fixture-install",
                                                            "combination_id": "macos-android-uiautomator2", "changed": True}), 0o600)
    _put(root / "records" / "service.json", json.dumps({"schema": 1, "state": "stopped", "operation_id": "fixture-stop",
                                                       "host": "127.0.0.1", "port": 4723, "base_path": ""}), 0o600)
    appium = root / "appium" / "node_modules" / "appium"
    driver = root / "driver-home" / "node_modules" / "appium-uiautomator2-driver"
    _put(appium / "package.json", json.dumps({"name": "appium", "version": "3.7.0"}))
    _put(appium / "index.js", "// immutable Appium entry, never executed\n")
    _put(driver / "package.json", json.dumps({"name": "appium-uiautomator2-driver", "version": "8.7.0"}))
    _put(driver / "lib" / "driver.js", "// immutable driver bytes\n")
    (driver / "node_modules").mkdir()
    (driver / "node_modules" / "appium").symlink_to(appium, target_is_directory=True)
    _put(root / "driver-home" / "node_modules" / ".cache" / "appium" / "extensions.yaml", "drivers: {uiautomator2: {version: 8.7.0}}\n")
    lock = home / "Library" / "Application Support" / "appium-connect-agent" / "runtime.lock"
    _put(lock, "persistent lock bytes\n", 0o600)
    lock.parent.chmod(0o700)
    node = _put(tmp_path / "tools" / "bin" / "node", "a frozen node executable, never executed\n", 0o755)
    java = tmp_path / "jdk"
    _put(java / "bin" / "java", "a frozen java executable, never executed\n", 0o755)
    _put(java / "release", 'JAVA_VERSION="21-fixture"\n')
    sdk = tmp_path / "sdk"
    _put(sdk / "platform-tools" / "adb", "an existing adb, never executed\n", 0o755)
    _put(sdk / "platform-tools" / "source.properties", "Pkg.Revision=36.0.0\n")
    _put(sdk / "build-tools" / "33.0.2" / "aapt", "frozen build tool\n")
    _put(sdk / "platforms" / "android-33" / "android.jar", "frozen API\n")
    _put(sdk / "system-images" / "private-image", "not needed by Appium\n")
    monkeypatch.setattr(mr, "_account_home", lambda: home)
    monkeypatch.setenv("PATH", str(node.parent) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("JAVA_HOME", str(java))
    monkeypatch.setenv("ANDROID_HOME", str(sdk))
    monkeypatch.setenv("ANDROID_SDK_ROOT", str(sdk))
    return {"home": home, "root": root, "node": node, "java": java, "sdk": sdk, "lock": lock, "appium": appium, "driver": driver}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    return make_managed_installation(tmp_path, monkeypatch)


def test_exact_identity_and_narrow_access_are_read_only(runtime, monkeypatch):
    before = {str(path): (path.read_bytes(), path.stat().st_mode) for path in runtime["home"].rglob("*") if path.is_file()}
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("text fixture launched a subprocess"))
    identity = mr.managed_runtime_identity()
    assert identity == mr.managed_runtime_identity()
    assert json.loads(json.dumps(identity)) == identity
    assert identity["backend"] == "appium_connect_agent"
    assert (identity["appiumVersion"], identity["driverVersion"]) == ("3.7.0", "8.7.0")
    access = mr.managed_runtime_access(identity)
    root = runtime["root"]
    assert set(access) == {"runtime_read_roots", "runtime_write_roots", "runtime_environment", "managed_service"}
    assert access["managed_service"] == {"nodePath": str(runtime["node"]), "appiumEntry": str(runtime["appium"] / "index.js"), "root": str(root)}
    assert set(access["runtime_write_roots"]) == {root / "records", root / "tmp", root / "cache", runtime["lock"]}
    reads = set(access["runtime_read_roots"])
    assert {root, runtime["node"], runtime["java"], runtime["sdk"] / "platform-tools"} <= reads
    assert not {runtime["home"], runtime["sdk"], runtime["sdk"].parent, Path("/opt/homebrew"), runtime["sdk"] / "system-images"} & reads
    assert runtime["lock"].parent not in access["runtime_write_roots"]
    assert access["runtime_environment"]["JAVA_HOME"] == str(runtime["java"])
    assert access["runtime_environment"]["ANDROID_HOME"] == access["runtime_environment"]["ANDROID_SDK_ROOT"] == str(runtime["sdk"])
    assert access["runtime_environment"]["APPIUM_HOME"] == str(root / "driver-home")
    after = {str(path): (path.read_bytes(), path.stat().st_mode) for path in runtime["home"].rglob("*") if path.is_file()}
    assert before == after


@pytest.mark.parametrize("component,version", [("appium", "3.6.0"), ("driver", "8.6.0")])
def test_exact_managed_versions_required(runtime, component, version):
    path = runtime[component] / "package.json"
    value = json.loads(path.read_text())
    value["version"] = version
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="exactly"):
        mr.managed_runtime_identity()


@pytest.mark.parametrize("part", ["node", "java", "sdk", "appium", "driver", "extensions", "installation"])
def test_immutable_runtime_drift_changes_identity(runtime, part):
    original = mr.managed_runtime_identity()
    paths = {"node": runtime["node"], "java": runtime["java"] / "release", "sdk": runtime["sdk"] / "platform-tools" / "adb",
             "appium": runtime["appium"] / "index.js", "driver": runtime["driver"] / "lib" / "driver.js",
             "extensions": runtime["root"] / "driver-home" / "node_modules" / ".cache" / "appium" / "extensions.yaml",
             "installation": runtime["root"] / "records" / "installation.json"}
    path = paths[part]
    path.write_text(path.read_text() + "\n")
    assert mr.managed_runtime_identity() != original


def test_mutable_records_cache_and_persistent_lock_do_not_drift(runtime, monkeypatch):
    original = mr.managed_runtime_identity()
    service = runtime["root"] / "records" / "service.json"
    value = json.loads(service.read_text())
    value.update(operation_id="another-normal-stop", port=55282)
    service.write_text(json.dumps(value))
    runtime["lock"].write_text("new lock contents\n")
    _put(runtime["root"] / "cache" / "normal-cache", "mutable\n")
    _put(runtime["root"] / "tmp" / "normal-tmp", "mutable\n")
    monkeypatch.setenv("HOME", str(runtime["home"] / "private-worker-home"))
    assert mr.managed_runtime_identity() == original
    runtime["lock"].unlink()
    assert mr.managed_runtime_identity() == original  # Lock existence is not process residue.


@pytest.mark.parametrize("relative,mode", [(".", 0o755), (".", 0o777), ("records", 0o777), ("managed.json", 0o644),
                                         ("records/service.json", 0o644)])
def test_unsafe_managed_permissions_rejected(runtime, relative, mode):
    (runtime["root"] / relative).chmod(mode)
    with pytest.raises(ValueError, match="ownership or permissions"):
        mr.managed_runtime_identity()


def test_other_account_managed_root_rejected(runtime, monkeypatch):
    uid = mr.os.getuid()
    monkeypatch.setattr(mr.os, "getuid", lambda: uid + 1)
    with pytest.raises(ValueError, match="ownership or permissions"):
        mr.managed_runtime_identity()


def test_runtime_symlinks_are_internal_and_identity_bound(runtime, tmp_path):
    alias = runtime["appium"] / "safe-entry.js"
    alias.symlink_to("index.js")
    identity = mr.managed_runtime_identity()
    assert any(row.get("symlink") == "index.js" for row in identity["appium"]["files"])
    outside = _put(tmp_path / "outside", "not part of managed install\n")
    alias.unlink()
    alias.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink escapes"):
        mr.managed_runtime_identity()


def test_managed_driver_appium_cross_tree_link_freezes_mapping_and_target(runtime):
    alias = runtime["driver"] / "node_modules" / "appium"
    original = mr.managed_runtime_identity()
    relative = alias.relative_to(runtime["root"] / "driver-home").as_posix()
    mapping = next(row for row in original["driverHome"]["files"] if row["path"] == relative)
    assert mapping == {"path": relative, "symlink": str(runtime["appium"]), "resolvedTarget": str(runtime["appium"])}
    entry = runtime["appium"] / "index.js"
    entry.write_text(entry.read_text() + "// peer target byte drift\n")
    changed = mr.managed_runtime_identity()
    assert changed["appium"]["sha256"] != original["appium"]["sha256"]
    assert changed != original
    alias.unlink()
    alias.symlink_to(entry)
    assert mr.managed_runtime_identity()["driverHome"]["sha256"] != changed["driverHome"]["sha256"]


@pytest.mark.parametrize("mutable", ["records", "tmp", "cache"])
def test_installation_links_cannot_target_mutable_managed_directories(runtime, mutable):
    alias = runtime["driver"] / "node_modules" / "appium"
    alias.unlink()
    alias.symlink_to(runtime["root"] / mutable, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink escapes"):
        mr.managed_runtime_identity()


@pytest.mark.parametrize("part", ["root", "records", "lock"])
def test_managed_control_paths_cannot_be_symlinks(runtime, part, tmp_path):
    path = runtime["root"] if part == "root" else runtime["root"] / "records" if part == "records" else runtime["lock"]
    target = tmp_path / f"moved-{part}"
    path.rename(target)
    path.symlink_to(target, target_is_directory=part != "lock")
    with pytest.raises(ValueError, match="ownership or permissions"):
        mr.managed_runtime_identity()


def test_running_service_record_refuses_offline_candidate(runtime):
    path = runtime["root"] / "records" / "service.json"
    value = json.loads(path.read_text())
    value["state"] = "running"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="not stopped"):
        mr.managed_runtime_identity()


@pytest.mark.parametrize("part", ["readRoots", "writeRoots", "environment", "backend", "appiumEntry"])
def test_access_rejects_rebound_permissions_or_backend(runtime, part):
    identity = copy.deepcopy(mr.managed_runtime_identity())
    if part in {"readRoots", "writeRoots"}:
        identity[part].append(str(runtime["home"]))
    elif part == "environment":
        identity[part]["APPIUM_HOME"] = str(runtime["home"])
    elif part == "backend":
        identity[part] = "uiautomator2"
    else:
        identity[part] = str(runtime["home"] / "different.js")
    with pytest.raises(ValueError):
        mr.managed_runtime_access(identity)


def test_static_linked_library_closure_is_precise(tmp_path, monkeypatch):
    node = _put(tmp_path / "node" / "bin" / "node", "image")
    library = _put(tmp_path / "node" / "lib" / "libnode.dylib", "image")
    extra = _put(tmp_path / "other-formula" / "lib" / "extra.dylib", "image")
    for path in (node, library, extra):
        path.write_bytes(b"\xcf\xfa\xed\xfe")
    def inspect(argv, **kwargs):
        flag, path = argv[1:]
        if flag == "-l":
            output = "cmd LC_RPATH\ncmdsize 48\npath @executable_path/../lib (offset 12)\n" if Path(path) == node else ""
        else:
            dependency = "@rpath/libnode.dylib" if Path(path) == node else str(extra) if Path(path) == library else "/usr/lib/libSystem.B.dylib"
            output = f"{path}:\n\t{dependency} (compatibility version 1.0.0, current version 1.0.0)\n"
        return subprocess.CompletedProcess(argv, 0, stdout=output, stderr="")
    monkeypatch.setattr(subprocess, "run", inspect)
    images = mr._linked_images([node])
    assert {row["path"] for row in images} == {str(library), str(extra)}
    assert all(row["sha256"] for row in images)


def test_linked_image_directory_and_file_symlink_aliases_are_frozen(runtime, tmp_path, monkeypatch):
    node = runtime["node"]
    node.write_bytes(b"\xcf\xfa\xed\xfe")
    install = tmp_path / "Cellar" / "llhttp" / "9.4.3"
    final = _put(install / "lib" / "libllhttp.9.4.3.dylib", "image")
    final.write_bytes(b"\xcf\xfa\xed\xfe")
    helper = _put(install / "lib" / "helper.dylib", "image")
    helper.write_bytes(b"\xcf\xfa\xed\xfe")
    file_alias = install / "lib" / "libllhttp.9.4.dylib"
    file_alias.symlink_to(final.name)
    opt = tmp_path / "opt"
    opt.mkdir()
    (opt / "llhttp").symlink_to(install, target_is_directory=True)
    load = opt / "llhttp" / "lib" / file_alias.name
    def inspect(argv, **kwargs):
        flag, path = argv[1:]
        dependency = str(load) if Path(path) == node else "@loader_path/helper.dylib" if Path(path).resolve() == final else "/usr/lib/libSystem.B.dylib"
        output = "" if flag == "-l" else f"{path}:\n\t{dependency} (compatibility version 1.0.0, current version 1.0.0)\n"
        return subprocess.CompletedProcess(argv, 0, stdout=output, stderr="")
    monkeypatch.setattr(subprocess, "run", inspect)
    identity = mr.managed_runtime_identity()
    row = next(row for row in identity["linkedImages"] if row["loadPath"] == str(load))
    helper_row = next(row for row in identity["linkedImages"] if row["path"] == str(helper))
    assert helper_row["aliasPaths"] == [str(load.parent / helper.name), str(helper)]
    assert row["aliasPaths"] == [str(load), str(file_alias), str(final)]
    assert row["symlinks"] == [{"path": str(opt / "llhttp"), "target": str(install)},
                               {"path": str(file_alias), "target": final.name}]
    assert row["path"] == str(final)
    reads = set(mr.managed_runtime_access(identity)["runtime_read_roots"])
    assert {load, file_alias, final, load.parent / helper.name, helper} <= reads
    assert not {tmp_path, opt, install, install / "lib"} & reads
    # Even a mapping-only change to the same bytes is part of the frozen identity.
    file_alias.unlink()
    file_alias.symlink_to(str(final))
    assert mr.managed_runtime_identity() != identity


def test_openssl_compiled_default_config_is_exactly_frozen_and_readable(runtime, tmp_path, monkeypatch):
    directory = tmp_path / "brew" / "etc" / "openssl@3"
    config = _put(directory / "openssl.cnf", "# existing OpenSSL defaults\nopenssl_conf = openssl_init\n")
    library = tmp_path / "brew" / "Cellar" / "openssl@3" / "3.6.4" / "lib" / "libcrypto.3.dylib"
    _put(library, f'fixture binary\0OPENSSLDIR: "{directory}"\0')
    images = [{"loadPath": str(library), "aliasPaths": [str(library)], "symlinks": [], **mr._file(library)}]
    monkeypatch.setattr(mr, "_linked_images", lambda executables: images)
    identity = mr.managed_runtime_identity()
    row, = identity["configurations"]
    assert row == {"kind": "openssl_default_config", "loadPath": str(config), "aliasPaths": [str(config)],
                   "symlinks": [], **mr._file(config)}
    access = mr.managed_runtime_access(identity)
    assert config in access["runtime_read_roots"]
    assert directory not in access["runtime_read_roots"]
    assert directory.parent not in access["runtime_read_roots"]
    assert config not in access["runtime_write_roots"]
    config.write_text(config.read_text() + "# config drift\n")
    assert mr.managed_runtime_identity() != identity
    # Config aliases are frozen separately from target bytes, including mapping-only drift.
    target = directory / "openssl-default.cnf"
    config.rename(target)
    config.symlink_to(target.name)
    linked = mr.managed_runtime_identity()
    linked_row, = linked["configurations"]
    assert linked_row["aliasPaths"] == [str(config), str(target)]
    assert linked_row["symlinks"] == [{"path": str(config), "target": target.name}]
    linked_access = mr.managed_runtime_access(linked)
    assert {config, target} <= set(linked_access["runtime_read_roots"])
    assert directory not in linked_access["runtime_read_roots"]
    config.unlink()
    config.symlink_to(str(target))
    remapped = mr.managed_runtime_identity()
    assert remapped["configurations"][0]["sha256"] == linked_row["sha256"]
    assert remapped != linked


def test_openssl_config_is_not_guessed_without_compiled_directory(runtime, tmp_path, monkeypatch):
    library = _put(tmp_path / "libcrypto.3.dylib", "no compiled OPENSSLDIR metadata\n")
    images = [{"loadPath": str(library), "aliasPaths": [str(library)], "symlinks": [], **mr._file(library)}]
    monkeypatch.setattr(mr, "_linked_images", lambda executables: images)
    with pytest.raises(ValueError, match="missing or ambiguous OpenSSL"):
        mr.managed_runtime_identity()


def test_missing_compiled_openssl_config_is_not_silently_skipped(runtime, tmp_path, monkeypatch):
    directory = tmp_path / "missing-config-directory"
    library = _put(tmp_path / "libcrypto.3.dylib", f'OPENSSLDIR: "{directory}"\0')
    images = [{"loadPath": str(library), "aliasPaths": [str(library)], "symlinks": [], **mr._file(library)}]
    monkeypatch.setattr(mr, "_linked_images", lambda executables: images)
    with pytest.raises(FileNotFoundError):
        mr.managed_runtime_identity()
