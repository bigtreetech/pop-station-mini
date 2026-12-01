# PopStation mini

English · [简体中文](README.zh-CN.md)

The PopStation mini Setup app connects to your Snapmaker U1 so you can adjust the preload distance or restore your original feeder settings.

## Download

Choose the portable package for your system on [GitHub Releases](https://github.com/bigtreetech/pop-station-mini/releases).

| System | How to open the app |
| --- | --- |
| Windows x64 | Double-click the file ending in `windows-x64.exe`. |
| macOS | Choose the Apple Silicon or Intel ZIP, extract it, and open `PopStationSetup.app`. |
| Linux x64 | Extract the `linux-x64.tar.gz` archive and run `PopStationSetup`. |

## Set up your printer

1. Enable Root Access on the U1 and connect your computer to the same local network.
2. Open the app, enter the IP address shown on the U1 screen, and click **Connect** to see the current feeder settings.
3. With the printer idle, check the preload limit and the distance for both feeders, then click **Apply settings**. The recommended limit is **2500 mm** and the recommended distance is **1800 mm**. You can edit both values.
4. Wait for the printer to restart and the app to verify the settings. If the IP address changes, enter the new address and click **Resume verification**.

To undo the changes, reconnect to the same printer and click **Restore feeder settings**. The backup stays on the printer, so you can restore it later.

The app uses your system language by default. You can switch languages in the window. Connection details and app preferences are kept for the current session.

## 3D print files

[Download 3MF](print-files/popstation_mini_printout.3mf) · [Download STL](print-files/popstation_mini_printout.stl)

[PopStation mini product guide](https://neo.bttwiki.com/en/docs/more-series/pop-module/popstation-mini/) · [Build from source](source/README.md)
