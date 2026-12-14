"""Files shipped in the Windows embeddable Python runtime."""

RUNTIME_EXTENSIONS = (
    "_asyncio.pyd", "_bz2.pyd", "_ctypes.pyd", "_decimal.pyd",
    "_elementtree.pyd", "_hashlib.pyd", "_lzma.pyd", "_multiprocessing.pyd",
    "_overlapped.pyd", "_queue.pyd", "_socket.pyd", "_sqlite3.pyd", "_ssl.pyd",
    "_uuid.pyd", "_wmi.pyd", "_zoneinfo.pyd", "pyexpat.pyd", "select.pyd",
    "unicodedata.pyd", "winsound.pyd",
)
RUNTIME_LIBRARIES = ("libcrypto-3.dll", "libffi-8.dll", "libssl-3.dll", "sqlite3.dll")
RUNTIME_REQUIRED = (
    "python.exe", "pythonw.exe", "python3.dll", "python313.dll",
    "python313._pth", "python313.zip", "vcruntime140.dll", "vcruntime140_1.dll",
    *RUNTIME_EXTENSIONS, *RUNTIME_LIBRARIES,
)
RUNTIME_IMPORT_PROBE = "import " + ", ".join(PathName.removesuffix(".pyd") for PathName in RUNTIME_EXTENSIONS)

