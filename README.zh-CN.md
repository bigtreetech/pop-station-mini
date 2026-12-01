# PopStation mini

[English](README.md) · 简体中文

用设置助手连接 Snapmaker U1，可以调整 PopStation mini 的预进料距离，也可以恢复原送料设置。

## 下载

在 [GitHub Releases](https://github.com/bigtreetech/pop-station-mini/releases) 选择对应系统的免安装包。

| 系统 | 下载后怎么打开 |
| --- | --- |
| Windows x64 | 双击 `windows-x64.exe` 结尾的文件 |
| macOS | 选择 Apple Silicon 或 Intel 版，解压后打开 `PopStationSetup.app` |
| Linux x64 | 解压 `linux-x64.tar.gz`，运行 `PopStationSetup` |

## 使用

1. 在 U1 上开启 Root 权限，确认电脑和打印机在同一局域网。
2. 打开助手，输入 U1 屏幕上显示的 IP，点击「连接」。连接后可查看当前送料设置。
3. 机器空闲时，确认预进料上限和左右送料器的距离，点击「应用设置」。推荐值为上限 **2500 mm**、距离 **1800 mm**，可按需修改。
4. 等待打印机重启和助手完成验证。如果 IP 变了，输入新 IP，点击「继续验证」。

需要撤销时，连接同一台打印机，点击「恢复原送料设置」。备份保存在打印机上，关闭助手后也可以回来恢复。

语言随系统选择，也可以在窗口里切换。连接信息和界面设置只在本次运行中使用。

## 3D 打印文件

[下载 3MF](print-files/popstation_mini_printout.3mf) · [下载 STL](print-files/popstation_mini_printout.stl)

[PopStation mini 产品说明](https://neo.bttwiki.com/zh/docs/more-series/pop-module/popstation-mini/) · [源码和构建](source/README.zh-CN.md)
