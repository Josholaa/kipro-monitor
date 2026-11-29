# PyInstaller recipe: one double-click app per platform.  Build with:  pyinstaller --noconfirm kipro.spec
import re, sys
version = re.search(r'^VERSION = "(\d+)"', open("kipro_monitor.py", encoding="utf-8").read(), re.M).group(1)
a = Analysis(["kipro_monitor.py"])
pyz = PYZ(a.pure)
if sys.platform == "darwin":
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Ki Pro Monitor", console=False, icon="icon.png")
    coll = COLLECT(exe, a.binaries, a.datas, name="Ki Pro Monitor")
    app = BUNDLE(coll, name="Ki Pro Monitor.app", icon="icon.png", bundle_identifier="local.kipromonitor",
                 version=version + ".0",
                 info_plist={
                     "NSHighResolutionCapable": True,
                     "NSLocalNetworkUsageDescription": "Ki Pro Monitor reads status from the Ki Pro recorders on your network.",
                 })
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="KiProMonitor", console=False, icon="icon.png")
