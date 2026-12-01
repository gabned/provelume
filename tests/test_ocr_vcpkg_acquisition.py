"""Verify the build-only vcpkg download with synthetic bytes and no network."""

import ctypes
import hashlib
import io
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import acquire_ocr_vcpkg as bootstrap

PAYLOAD = b"synthetic unsigned test bytes"
TAG = "2026-01-15"
ASSET_ID = 123456
API_URL = f"https://api.github.com/repos/microsoft/vcpkg-tool/releases/assets/{ASSET_ID}"
DELIVERY_URL = "https://release-assets.githubusercontent.com/synthetic/vcpkg.exe"


class ChunkedResponse(io.BytesIO):
    status = 200
    headers = {"Content-Type": "application/octet-stream"}

    def __init__(self, data):
        super().__init__(data)
        self.read_sizes = []

    def geturl(self):
        return DELIVERY_URL

    def read(self, size=-1):
        assert size > 0, "the bootstrap must request a bounded number of bytes"
        self.read_sizes.append(size)
        return super().read(min(5, size))


@pytest.fixture
def checkout(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "vcpkg-tool-metadata.txt").write_text(
        f"VCPKG_TOOL_RELEASE_TAG={TAG}\n", encoding="utf-8"
    )
    return tmp_path


@pytest.fixture
def pin():
    return {
        "release_tag": TAG,
        "asset_id": ASSET_ID,
        "size_bytes": len(PAYLOAD),
        "sha256": hashlib.sha256(PAYLOAD).hexdigest(),
    }


def test_streamed_asset_matches_pin_before_it_becomes_the_builder(checkout, pin, monkeypatch):
    response = ChunkedResponse(PAYLOAD)
    open_asset = Mock(return_value=response)
    monkeypatch.setattr(bootstrap, "open_asset", open_asset)
    target = checkout / "vcpkg.exe"
    checked = []

    def trust_staged_file(path, stream):
        assert not target.exists()
        assert stream.tell() == 0 and stream.read() == PAYLOAD
        checked.append(path)

    monkeypatch.setattr(bootstrap, "verify_authenticode", trust_staged_file)
    assert bootstrap.acquire_vcpkg(checkout, pin) == target
    open_asset.assert_called_once_with(ASSET_ID)
    assert len(checked) == 1
    assert response.closed and len(response.read_sizes) > 1
    assert target.read_bytes() == PAYLOAD
    assert sorted(p.name for p in checkout.iterdir()) == ["scripts", "vcpkg.exe"]


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing semantics")
def test_staged_tool_is_exclusive_through_verification_and_readable_after_install(
    checkout, pin, monkeypatch
):
    monkeypatch.setattr(bootstrap, "open_asset", lambda _id: ChunkedResponse(PAYLOAD))

    def inspect_locked_file(path, stream):
        assert stream.read() == PAYLOAD
        with pytest.raises(PermissionError):
            path.read_bytes()

    monkeypatch.setattr(bootstrap, "verify_authenticode", inspect_locked_file)
    target = bootstrap.acquire_vcpkg(checkout, pin)
    assert target.read_bytes() == PAYLOAD


@pytest.mark.parametrize("failure", ["short", "extra", "digest"])
def test_rejected_asset_cleans_staging_and_exposes_no_builder(
    checkout, pin, monkeypatch, failure
):
    data = PAYLOAD
    if failure == "short":
        pin["size_bytes"] = 8 * 1024 * 1024
    elif failure == "extra":
        data += b"!"
    elif failure == "digest":
        data = bytes(len(PAYLOAD))
    response = ChunkedResponse(data)
    monkeypatch.setattr(bootstrap, "open_asset", lambda _asset_id: response)
    signature = Mock(side_effect=AssertionError("unverified bytes reached Authenticode"))
    monkeypatch.setattr(bootstrap, "verify_authenticode", signature)

    with pytest.raises(ValueError):
        bootstrap.acquire_vcpkg(checkout, pin)

    assert response.closed
    if failure == "short":
        assert max(response.read_sizes) < pin["size_bytes"]
    signature.assert_not_called()
    assert list(checkout.iterdir()) == [checkout / "scripts"]


def test_native_trust_refusal_closes_state_and_removes_the_staged_tool(checkout, pin, monkeypatch):
    monkeypatch.setattr(bootstrap, "open_asset", lambda _id: ChunkedResponse(PAYLOAD))
    handle = 123
    actions = []

    def verify(_window, _action, data_ptr):
        state = ctypes.cast(data_ptr, ctypes.POINTER(bootstrap.TrustData)).contents
        actions.append(state.dwStateAction)
        assert state.pFile.contents.hFile == handle
        return -1 if state.dwStateAction == 1 else 0

    native_verify = bootstrap.verify_authenticode

    def check_signature(path, stream):
        with monkeypatch.context() as patch:
            patch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=lambda _: handle))
            wintrust = SimpleNamespace(WinVerifyTrust=verify)
            patch.setattr(ctypes, "WinDLL", lambda *_, **_kw: wintrust, raising=False)
            native_verify(path, stream)

    monkeypatch.setattr(bootstrap, "verify_authenticode", check_signature)
    with pytest.raises(ValueError, match="Authenticode"):
        bootstrap.acquire_vcpkg(checkout, pin)
    assert actions == [1, 2]  # WTD_STATEACTION_VERIFY, WTD_STATEACTION_CLOSE
    assert list(checkout.iterdir()) == [checkout / "scripts"]


def test_checkout_tag_must_match_the_locked_asset_before_download(checkout, pin, monkeypatch):
    pin["release_tag"] = "2026-01-16"
    monkeypatch.setattr(bootstrap, "open_asset", lambda *_: pytest.fail("unexpected download"))
    with pytest.raises(ValueError):
        bootstrap.acquire_vcpkg(checkout, pin)
    assert list(checkout.iterdir()) == [checkout / "scripts"]


def test_download_uses_github_release_asset_api_and_only_the_delivery_redirect(monkeypatch):
    response = ChunkedResponse(PAYLOAD)
    requests = []
    redirects = []
    tls_handlers = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    provider = SimpleNamespace(SSLContext=Mock(return_value=context))
    monkeypatch.setitem(sys.modules, "pip._vendor", SimpleNamespace(truststore=provider))

    class Opener:
        def open(self, request, *, timeout):
            assert timeout > 0
            requests.append(request)
            return response

    def make_opener(*handlers):
        redirects.extend(h for h in handlers if isinstance(h, bootstrap.AssetRedirects))
        tls_handlers.extend(h for h in handlers if isinstance(h, urllib.request.HTTPSHandler))
        return Opener()

    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(urllib.request, "build_opener", make_opener)
    with bootstrap.open_asset(ASSET_ID) as opened:
        assert opened is response
    provider.SSLContext.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
    (tls_handler,) = tls_handlers
    assert tls_handler._context is context
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    (request,) = requests
    assert request.full_url == API_URL
    assert request.get_method() == "GET"
    assert request.get_header("Accept") == "application/octet-stream"
    assert not request.has_header("Authorization")
    (handler,) = redirects
    delivery = handler.redirect_request(request, None, 302, "Found", {}, DELIVERY_URL)
    assert delivery.full_url == DELIVERY_URL
    with pytest.raises(ValueError):
        handler.redirect_request(delivery, None, 302, "Found", {}, "https://example.invalid/asset")


def test_certificate_refusal_cleans_staging_and_exposes_no_builder(checkout, pin, monkeypatch):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    monkeypatch.setattr(bootstrap, "asset_tls_context", lambda: context)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    opener = Mock()
    refusal = ssl.SSLCertVerificationError("synthetic refusal")
    opener.open.side_effect = urllib.error.URLError(refusal)
    make_opener = Mock(return_value=opener)
    monkeypatch.setattr(urllib.request, "build_opener", make_opener)
    signature = Mock()
    monkeypatch.setattr(bootstrap, "verify_authenticode", signature)

    with pytest.raises(ValueError, match="TLS certificate verification failed"):
        bootstrap.acquire_vcpkg(checkout, pin)

    make_opener.assert_called_once()
    opener.open.assert_called_once()
    signature.assert_not_called()
    assert list(checkout.iterdir()) == [checkout / "scripts"]


def test_missing_tls_provider_stops_before_opening_the_network(monkeypatch):
    monkeypatch.setitem(sys.modules, "pip._vendor", None)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    make_opener = Mock(side_effect=AssertionError("unexpected network opener"))
    monkeypatch.setattr(urllib.request, "build_opener", make_opener)
    with pytest.raises(ImportError):
        bootstrap.open_asset(ASSET_ID)
    make_opener.assert_not_called()


def test_windows_builder_checks_acquisition_and_version_before_installing_from_source():
    root = Path(__file__).resolve().parents[1]
    script = (root / "scripts/build_windows_ocr_kit.ps1").read_text(encoding="utf-8")
    locked_pip = script.index('build-lock/sbom-runtime-pip.requirements.txt"')
    acquire = script.index('scripts/acquire_ocr_vcpkg.py" $Vcpkg')
    version = script.index('& "$Vcpkg/vcpkg.exe" version --disable-metrics')
    marker = script.index('Set-Content -LiteralPath "$Vcpkg/vcpkg.disable-metrics"')
    install = script.index('& "$Vcpkg/vcpkg.exe" install')
    assert locked_pip < acquire < version < marker < install
    abort_on_failure = r"^\s*if\s*\(\$LASTEXITCODE -ne 0\)\s*\{\s*throw\b"
    assert re.search(abort_on_failure, script[acquire:version], re.MULTILINE)
    assert re.search(abort_on_failure, script[version:marker], re.MULTILINE)
    assert '$env:VCPKG_BINARY_SOURCES = "clear"' in script[marker:install]
    assert '$env:VCPKG_DISABLE_METRICS = "1"' in script[marker:install]
