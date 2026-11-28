# PyInstaller: tek dosya `hmut` ikilisi (Python kurulumu gerektirmez).
#   pyinstaller packaging/hmut.spec --clean --noconfirm
# Windows x86 (32-bit ODBC) için 32-bit Python ile ayrıca derlenir.
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

hidden = (
    collect_submodules("sqlalchemy.dialects")
    + collect_submodules("sqlglot.dialects")
    + ["pyodbc", "psycopg", "pymysql", "keyring.backends"]
)
a = Analysis(
    ["../src/hmut/__main__.py"],
    pathex=["../src"],
    datas=collect_data_files("hmut", includes=["templates/**/*"]),
    hiddenimports=hidden,
    excludes=["tkinter", "pytest"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, name="hmut", console=True, upx=False)
