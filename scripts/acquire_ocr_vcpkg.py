"""Acquire the locked Windows OCR build tool without running the downloaded executable."""

import argparse
import ctypes
import hashlib
import json
import os
import re
import ssl
import tempfile
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit


class AssetRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if (
            target.scheme != "https"
            or target.hostname != "release-assets.githubusercontent.com"
            or target.port not in (None, 443)
            or target.username is not None
            or target.password is not None
        ):
            raise ValueError("Unexpected GitHub release asset redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def asset_tls_context():
    # The OCR build installs the hash-locked pip before invoking this script. Its
    # vendored truststore verifies the server name and chain with Windows CryptoAPI.
    from pip._vendor import truststore

    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.set_alpn_protocols(["http/1.1"])
    return context


def open_asset(asset_id):
    if type(asset_id) is not int or asset_id <= 0:
        raise ValueError("Invalid vcpkg release asset ID")
    request = urllib.request.Request(
        f"https://api.github.com/repos/microsoft/vcpkg-tool/releases/assets/{asset_id}",
        headers={"Accept": "application/octet-stream"},
    )
    # Keep ordinary HTTPS proxy routing without forwarding ambient proxy credentials.
    proxy = urllib.request.getproxies().get("https")
    if proxy:
        target = urlsplit(proxy if "://" in proxy else "//" + proxy)
        if target.username is not None or target.password is not None:
            raise ValueError("The vcpkg build requires an anonymous HTTPS proxy")
    proxies = {"https": proxy} if proxy else {}
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler(proxies), AssetRedirects(),
        urllib.request.HTTPSHandler(context=asset_tls_context()),
    )
    try:
        return opener.open(request, timeout=30)
    except urllib.error.HTTPError as error:
        error.close()
        raise ValueError(f"GitHub release asset returned HTTP {error.code}") from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, ssl.SSLCertVerificationError):
            raise ValueError("GitHub release asset TLS certificate verification failed") from None
        raise ValueError("Could not retrieve the locked GitHub release asset") from None
    except (OSError, ValueError):
        # A redirect can contain a signed URL. Keep it out of build diagnostics.
        raise ValueError("Could not retrieve the locked GitHub release asset") from None


class StrongSignPolicy(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32), ("dwInfoChoice", ctypes.c_uint32), ("pszOID", ctypes.c_char_p),
    ]


class SignatureSettings(ctypes.Structure):
    _fields_ = [
        ("cbStruct", ctypes.c_uint32), ("dwIndex", ctypes.c_uint32), ("dwFlags", ctypes.c_uint32),
        ("cSecondarySigs", ctypes.c_uint32), ("dwVerifiedSigIndex", ctypes.c_uint32),
        ("pCryptoPolicy", ctypes.POINTER(StrongSignPolicy)),
    ]


class TrustFile(ctypes.Structure):
    _fields_ = [
        ("cbStruct", ctypes.c_uint32), ("pcwszFilePath", ctypes.c_wchar_p),
        ("hFile", ctypes.c_void_p), ("pgKnownSubject", ctypes.c_void_p),
    ]


class TrustData(ctypes.Structure):
    _fields_ = [
        ("cbStruct", ctypes.c_uint32), ("pPolicyCallbackData", ctypes.c_void_p),
        ("pSIPClientData", ctypes.c_void_p), ("dwUIChoice", ctypes.c_uint32),
        ("fdwRevocationChecks", ctypes.c_uint32), ("dwUnionChoice", ctypes.c_uint32),
        ("pFile", ctypes.POINTER(TrustFile)), ("dwStateAction", ctypes.c_uint32),
        ("hWVTStateData", ctypes.c_void_p), ("pwszURLReference", ctypes.c_wchar_p),
        ("dwProvFlags", ctypes.c_uint32), ("dwUIContext", ctypes.c_uint32),
        ("pSignatureSettings", ctypes.POINTER(SignatureSettings)),
    ]


def verify_authenticode(path, stream):
    """Apply the Windows trust policy used by Microsoft's tls12-download to the same file."""
    import msvcrt

    file = TrustFile(ctypes.sizeof(TrustFile), str(path), msvcrt.get_osfhandle(stream.fileno()))
    # CERT_STRONG_SIGN_OID_INFO_CHOICE and szOID_CERT_STRONG_SIGN_OS_1.
    policy = StrongSignPolicy(ctypes.sizeof(StrongSignPolicy), 2, b"1.3.6.1.4.1.311.72.1.1")
    settings = SignatureSettings(
        cbStruct=ctypes.sizeof(SignatureSettings), pCryptoPolicy=ctypes.pointer(policy)
    )
    data = TrustData(
        cbStruct=ctypes.sizeof(TrustData),
        dwUIChoice=2,  # WTD_UI_NONE
        fdwRevocationChecks=1,  # WTD_REVOKE_WHOLECHAIN
        dwUnionChoice=1,  # WTD_CHOICE_FILE
        pFile=ctypes.pointer(file),
        dwStateAction=1,  # WTD_STATEACTION_VERIFY
        dwProvFlags=0x40,  # WTD_REVOCATION_CHECK_CHAIN
        pSignatureSettings=ctypes.pointer(settings),
    )
    action = ctypes.create_string_buffer(uuid.UUID("00aac56b-cd44-11d0-8cc2-00c04fc295ee").bytes_le)
    verify = ctypes.WinDLL("wintrust.dll", winmode=0x800).WinVerifyTrust  # System32
    verify.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(TrustData)]
    verify.restype = ctypes.c_int32
    try:
        result = verify(-1, action, ctypes.byref(data))
    finally:
        data.dwStateAction = 2  # WTD_STATEACTION_CLOSE
        verify(-1, action, ctypes.byref(data))
    if result != 0:
        raise ValueError(f"vcpkg Authenticode verification failed (0x{result & 0xFFFFFFFF:08x})")


@contextmanager
def open_staged(path):
    if os.name != "nt":
        with path.open("x+b") as output:
            yield output
        return

    import msvcrt

    kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)
    create = kernel.CreateFileW
    create.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    create.restype = ctypes.c_void_p
    # FILE_READ_DATA | FILE_WRITE_DATA | DELETE, no sharing, CREATE_NEW, FILE_ATTRIBUTE_NORMAL.
    handle = create(str(path), 0x10003, 0, None, 1, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(ctypes.c_void_p(handle))
        raise

    def delete_on_close(enabled):
        delete = ctypes.c_ubyte(enabled)  # FILE_DISPOSITION_INFO.DeleteFile
        if not kernel.SetFileInformationByHandle(
            ctypes.c_void_p(handle), 4, ctypes.byref(delete), ctypes.sizeof(delete)
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    with os.fdopen(fd, "w+b") as output:
        # If interrupted while downloading or verifying, Windows removes the unverified file.
        delete_on_close(True)
        yield output
        delete_on_close(False)


def acquire_vcpkg(checkout, pin):
    metadata = (checkout / "scripts/vcpkg-tool-metadata.txt").read_text(encoding="utf-8")
    tags = re.findall(r"^VCPKG_TOOL_RELEASE_TAG=([^\r\n]*)$", metadata, re.MULTILINE)
    if tags != [pin["release_tag"]] or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", tags[0]):
        raise ValueError("Locked vcpkg tool tag differs from the checkout")
    size = pin["size_bytes"]
    if type(size) is not int or size <= 0 or not re.fullmatch("[0-9a-f]{64}", pin["sha256"]):
        raise ValueError("Invalid vcpkg tool integrity lock")
    destination = checkout / "vcpkg.exe"
    if os.path.lexists(destination):
        raise FileExistsError("A fresh vcpkg build directory is required")
    with tempfile.TemporaryDirectory(prefix="ocr-vcpkg-", dir=checkout) as temp:
        staged = Path(temp) / "vcpkg.exe"
        with open_staged(staged) as output:
            with open_asset(pin["asset_id"]) as response:
                if response.status != 200:
                    raise ValueError("Incomplete HTTP response for vcpkg")
                remaining = size
                while True:
                    block = response.read(min(128 * 1024, remaining + 1))
                    if len(block) > remaining:
                        raise ValueError("vcpkg acquisition size limit exceeded")
                    if not block:
                        break
                    output.write(block)
                    remaining -= len(block)
            output.seek(0)
            if remaining or hashlib.file_digest(output, "sha256").hexdigest() != pin["sha256"]:
                raise ValueError("Locked vcpkg tool bytes differ")
            output.seek(0)
            verify_authenticode(staged, output)
        staged.rename(destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("The OCR build requires native Windows")
    lock = Path(__file__).resolve().parents[1] / "packaging/ocr/windows-py312-x64.json"
    acquire_vcpkg(args.checkout, json.loads(lock.read_text(encoding="utf-8"))["vcpkg"]["tool"])


if __name__ == "__main__":
    main()
