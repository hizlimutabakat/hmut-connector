# PyInstaller: tek dosya `hmut` ikilisi (Python kurulumu gerektirmez).
#   pyinstaller packaging/hmut.spec --clean --noconfirm
# Windows x86 (32-bit ODBC) için 32-bit Python ile ayrıca derlenir.
import re
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# Sürüm işareti: ikili, açılan dosyaların kendisine ait olduğunu buradan anlar (hmut/bootstrap.py).
root = Path(SPECPATH).parent
version = re.search(r'__version__ = "([^"]+)"', (root / "src/hmut/__init__.py").read_text("utf-8"))[1]
marker = Path(workpath) / f"hmut-{version}.build"
marker.parent.mkdir(parents=True, exist_ok=True)
marker.write_text(version)

hidden = (
    collect_submodules("sqlalchemy.dialects")
    + collect_submodules("sqlglot.dialects")
    + ["pyodbc", "psycopg", "pymysql", "keyring.backends"]
)
a = Analysis(
    ["../src/hmut/__main__.py"],
    pathex=["../src"],
    datas=collect_data_files("hmut", includes=["templates/**/*"]) + [(str(marker), ".")],
    hiddenimports=hidden,
    excludes=["tkinter", "pytest"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, name="hmut", console=True, upx=False)
