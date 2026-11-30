# PyInstaller recipe: one double-click app per platform.  Build with:  pyinstaller --noconfirm kipro.spec
import os, re, sys
# On the build machine, CODESIGN_IDENTITY names the Developer ID certificate. Without it the Mac app is unsigned.
identity = os.environ.get("CODESIGN_IDENTITY") or None
ents = "entitlements.plist" if identity else None
version = re.search(r'^VERSION = "(\d+)"', open("kipro_monitor.py", encoding="utf-8").read(), re.M).group(1)
a = Analysis(["kipro_monitor.py"])
pyz = PYZ(a.pure)
if sys.platform == "darwin":
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Ki Pro Monitor", console=False, icon="icon.png",
              codesign_identity=identity, entitlements_file=ents)
    coll = COLLECT(exe, a.binaries, a.datas, name="Ki Pro Monitor")
    app = BUNDLE(coll, name="Ki Pro Monitor.app", icon="icon.png", bundle_identifier="local.kipromonitor",
                 codesign_identity=identity, entitlements_file=ents,
                 version=version + ".0",
                 info_plist={
                     "NSHighResolutionCapable": True,
                     "NSLocalNetworkUsageDescription": "Ki Pro Monitor reads status from the Ki Pro recorders on your network.",
                 })
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="KiProMonitor", console=False, icon="icon.png")
