"""Desktop-only Windows DPAPI storage; otherwise host secret references.

No general host credential write API is claimed. Raw values never enter node
config, data sources, Agent tools, snapshots or error strings.
"""
import ctypes
import os
from ctypes import wintypes


class Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def crypt(value, decrypt=False):
    if os.name != "nt":
        raise ValueError("本机凭据保存需要 Windows；此平台请使用宿主环境密钥引用")
    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    output = Blob()
    api = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not api(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise ValueError("本机凭据加密或解密失败，请重新保存授权码")
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(output.pbData)


def save(path, value):
    # Validate manually: a Pydantic error must never echo the secret input.
    if not isinstance(value, str) or not value or "\0" in value or len(value.encode()) > 16000:
        raise ValueError("授权码应为非空文本，最长 16 KB")
    blob = crypt(value.encode())
    temp = path / "smtp.dpapi.tmp"
    temp.write_bytes(blob)
    temp.replace(path / "smtp.dpapi")


def resolve(path, resolver, reference):
    file = path / "smtp.dpapi"
    if file.is_file():
        return crypt(file.read_bytes(), decrypt=True).decode()
    value = resolver(reference) if resolver else None
    if not value:
        raise ValueError("请先保存 SMTP 授权码，或配置后端环境密钥引用")
    return value
