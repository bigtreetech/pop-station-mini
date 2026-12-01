# 开发与构建

[English](README.md) · 简体中文

在本目录使用带 Tk 的 Python 3.12。

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python app.py
```

用 `python app.py --demo` 可试用模拟打印机，演示模式只需 Python 和 Tk。

## 设备适配

发布包使用 `profiles.json`。适配规则按配置路径、送料源码和配置解析器指纹匹配。实现相同的固件可共用一条规则。调试时可用 `POPSTATION_PROFILES` 指定另一份适配表。

## 发包

推送到 `master` 后，[GitHub Actions](https://github.com/bigtreetech/pop-station-mini/actions/workflows/build.yml) 会为 Windows x64、Linux x64、macOS Intel 和 macOS Apple Silicon 打包。四个包通过自检后，以 `v1.0.<构建编号>` 发布到 [GitHub Releases](https://github.com/bigtreetech/pop-station-mini/releases)。

在 Mac 上也可运行 `python build_macos.py`，ZIP 会生成在 `dist/`。Intel Mac 构建需要 OpenSSL 和 Rust，可通过 `brew install openssl@3 rust` 安装。
