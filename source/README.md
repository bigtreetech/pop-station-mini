# Build from source

English · [简体中文](README.zh-CN.md)

Run these commands from this directory with Python 3.12 and Tk.

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python app.py
```

Run `python app.py --demo` to try the app with a simulated printer. Demo mode needs only Python and Tk.

## Device profiles

The app ships with `profiles.json`. Profiles match the configuration path and fingerprints of the feeder source and configuration parser. Firmware versions with the same implementation can share a profile. To try a different profile file, set `POPSTATION_PROFILES` to its path.

## Release builds

A push to `master` triggers [GitHub Actions](https://github.com/bigtreetech/pop-station-mini/actions/workflows/build.yml) to build packages for Windows x64, Linux x64, macOS Intel, and macOS Apple Silicon. After all four packages pass their self-tests, the workflow publishes them as `v1.0.<build number>` on [GitHub Releases](https://github.com/bigtreetech/pop-station-mini/releases).

To build locally on a Mac, run `python build_macos.py`. The ZIP is written to `dist/`. Intel builds require OpenSSL and Rust, available via `brew install openssl@3 rust`.
