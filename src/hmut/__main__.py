from hmut.bootstrap import ensure_own_files

ensure_own_files()  # diğer modüllerden önce: yanlış sürümün kütüphaneleri yüklenmesin

from hmut.cli import main  # noqa: E402

main()
