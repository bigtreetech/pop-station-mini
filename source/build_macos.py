"""Build a portable PopStation mini package on a Mac."""
import argparse
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path


def install_build_dependencies(python, source, architecture):
    command = [python, "-m", "pip", "install", "-r", str(source / "requirements.txt"), "pyinstaller>=6,<7"]
    environment = os.environ.copy()
    if architecture == "intel":
        # New cryptography releases have no Intel wheel. Link OpenSSL statically so
        # PyInstaller cannot substitute the libssl used by Python's ssl module.
        openssl_dir = environment.get("OPENSSL_DIR")
        if not openssl_dir and shutil.which("brew"):
            openssl_dir = subprocess.check_output(["brew", "--prefix", "openssl@3"], text=True).strip()
        if not openssl_dir or not all((Path(openssl_dir) / "lib" / name).is_file()
                                      for name in ("libssl.a", "libcrypto.a")) or not shutil.which("cargo"):
            raise SystemExit("Intel builds need OpenSSL 3 static libraries and Rust. Run: brew install openssl@3 rust")
        environment.update(OPENSSL_DIR=openssl_dir, OPENSSL_STATIC="1")
        command.extend(["--no-binary=cryptography", "--no-cache-dir"])
    subprocess.run(command, env=environment, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--use-current-environment", action="store_true",
                        help="Use the PyInstaller and SSH dependencies already installed in this Python.")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Run this builder on macOS.")
    if sys.version_info < (3, 10):
        parser.error("Use Python 3.10 or newer.")
    architecture = {"arm64": "apple-silicon", "x86_64": "intel"}.get(platform.machine())
    if architecture is None:
        parser.error("Use an Intel or Apple Silicon Python build.")
    try:
        subprocess.run([sys.executable, "-c", "import tkinter; tkinter.Tcl().eval('info patchlevel')"],
                       capture_output=True, check=True)
    except subprocess.CalledProcessError:
        parser.error("Use a Python build with Tcl/Tk support.")

    source = Path(__file__).resolve().parent
    output = source / "dist"
    output.mkdir(exist_ok=True)
    app_name = "PopStationSetup"
    archive = output / f"{app_name}-macos-{architecture}.zip"

    with tempfile.TemporaryDirectory(prefix="popstation-macos-build-") as directory:
        work = Path(directory)
        python = sys.executable
        if not args.use_current_environment:
            environment = work / "venv"
            venv.EnvBuilder(with_pip=True).create(environment)
            python = str(environment / "bin" / "python")
            install_build_dependencies(python, source, architecture)

        subprocess.run([
            python, "-m", "PyInstaller", "--windowed", "--onedir", "--name", app_name,
            "--osx-bundle-identifier", "com.biqu.popstationsetup", "--icon", str(source / "assets/logo.icns"),
            "--add-data", f"{source / 'profiles.json'}:.", "--add-data", f"{source / 'assets/logo.png'}:assets",
            "--distpath", str(work / "dist"), "--workpath", str(work / "build"), "--specpath", str(work),
            str(source / "app.py"),
        ], check=True)
        bundle = work / "dist" / f"{app_name}.app"
        subprocess.run([str(bundle / "Contents" / "MacOS" / app_name), "--self-test", "--require-profiles"], check=True)

        with tempfile.TemporaryDirectory(prefix=".macos-package-", dir=output) as staging:
            staged = Path(staging) / archive.name
            subprocess.run(["ditto", "-c", "-k", "--keepParent", str(bundle), str(staged)], check=True)
            staged.replace(archive)

    print(archive)


if __name__ == "__main__":
    main()
