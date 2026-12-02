# -*- coding: utf-8 -*-
"""
PRO License Gate for Build Pro Plugin.
Features:
1. Dynamic Remote Verification with Render backend.
2. 30-Day Guaranteed Offline Lease: Once verified, customer is guaranteed
   uninterrupted access for their full 30 days even if internet or server is down.
3. Cryptographically signed offline vault to prevent date tampering.
"""

import os
import json
import base64
import hashlib
import hmac
import platform
import uuid
from datetime import datetime, timezone, timedelta

from qgis.core import Qgis, QgsBlockingNetworkRequest, QgsMessageLog, QgsSettings
from qgis.PyQt.QtNetwork import QNetworkRequest
from qgis.PyQt.QtCore import QUrl, QByteArray

SETTINGS_KEY = "BuildPro/license_key"
LEASE_KEY = "BuildPro/offline_lease"
BACKEND_URL = "https://buildpro-backend.onrender.com"

# Internal salt for offline lease verification (never exposed)
_LEASE_SALT = b"BuildPro@2026#OfflineLeaseGuarantee#TM&RS"

# In-memory volatile cache (RAM only)
_IN_MEMORY_ENGINE_KEY = None
_CACHED_LICENSE_DATA = None


def get_machine_fingerprint():
    """
    Generate a 100% permanent, stable hardware identifier for this computer.
    Reads OS-level MachineGuid (Windows), machine-id (Linux), or IOPlatformUUID (macOS),
    falling back to a persistent UUID stored in QGIS settings (never unstable MAC addresses).
    """
    raw_id = None

    # 1. Windows permanent Registry MachineGuid
    try:
        if os.name == "nt":
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography"
            )
            val, _ = winreg.QueryValueEx(key, "MachineGuid")
            winreg.CloseKey(key)
            if val:
                raw_id = str(val).strip()
    except Exception as exc:
        QgsMessageLog.logMessage(f"BuildPro Windows MachineGuid lookup skipped: {exc}", "BuildPro", Qgis.MessageLevel.Info)

    # 2. Linux /etc/machine-id or /var/lib/dbus/machine-id
    if not raw_id:
        for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            try:
                if os.path.exists(path):
                    with open(path, "r", encoding="utf-8") as f:
                        val = f.read().strip()
                        if val:
                            raw_id = val
                            break
            except Exception as exc:
                QgsMessageLog.logMessage(f"BuildPro Linux machine-id lookup skipped: {exc}", "BuildPro", Qgis.MessageLevel.Info)

    # 3. Guaranteed persistent fallback stored in QgsSettings (macOS & fallback)
    if not raw_id:
        settings = QgsSettings()
        saved_uid = settings.value("BuildPro/device_uuid", "").strip()
        if not saved_uid:
            saved_uid = str(uuid.uuid4())
            settings.setValue("BuildPro/device_uuid", saved_uid)
        raw_id = f"{platform.node()}:{saved_uid}"

    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]


def get_machine_name():
    """Returns friendly human-readable PC name."""
    try:
        return platform.node() or "Desktop PC"
    except Exception:
        return "Desktop PC"


def _compute_signature(key, expires_at, machine_id=""):
    """HMAC signature to prevent users from tampering with expiration date or copying lease to another PC."""
    msg = f"{key}:{expires_at}:{machine_id}".encode("utf-8")
    return hmac.new(_LEASE_SALT, msg, hashlib.sha256).hexdigest()


def _encrypt_vault(engine_key_bytes, license_key):
    """Encrypt engine key for local storage using key-derived hash."""
    derived = hashlib.sha256(license_key.encode("utf-8") + _LEASE_SALT).digest()
    return bytes([b ^ derived[i % len(derived)] for i, b in enumerate(engine_key_bytes)])


def _decrypt_vault(enc_bytes, license_key):
    """Decrypt engine key from local storage."""
    derived = hashlib.sha256(license_key.encode("utf-8") + _LEASE_SALT).digest()
    return bytes([b ^ derived[i % len(derived)] for i, b in enumerate(enc_bytes)])


def get_saved_key():
    """Return the saved license key from QGIS settings."""
    return QgsSettings().value(SETTINGS_KEY, "").strip()


def save_key(key):
    """Save license key to QGIS settings."""
    QgsSettings().setValue(SETTINGS_KEY, key.strip())


def clear_key():
    """Remove stored license key and wipe offline lease and memory cache."""
    global _IN_MEMORY_ENGINE_KEY, _CACHED_LICENSE_DATA
    _IN_MEMORY_ENGINE_KEY = None
    _CACHED_LICENSE_DATA = None
    QgsSettings().remove(SETTINGS_KEY)
    QgsSettings().remove(LEASE_KEY)


def _load_offline_lease():
    """Load and validate the 30-day offline lease from local storage, checking machine binding."""
    raw = QgsSettings().value(LEASE_KEY, "")
    if not raw:
        return None
    try:
        data = json.loads(raw)
        key = data.get("key", "")
        expires_at_str = data.get("expires_at", "")
        sig = data.get("sig", "")
        vault_b64 = data.get("vault", "")
        lease_machine = data.get("machine_id", "")
        current_machine = get_machine_fingerprint()

        # Check machine binding - cannot use offline lease on a different PC!
        if lease_machine and lease_machine != current_machine:
            return None

        # Verify signature
        if sig != _compute_signature(key, expires_at_str, lease_machine):
            # Backward compatibility check without machine_id
            if sig != _compute_signature(key, expires_at_str, ""):
                return None

        # Parse expiry
        if "T" in expires_at_str:
            expires_at = datetime.fromisoformat(expires_at_str.replace("Z", "+00:00"))
        else:
            expires_at = datetime.fromisoformat(expires_at_str).replace(tzinfo=timezone.utc)

        now = datetime.now(timezone.utc)
        if now > expires_at:
            # Lease expired
            return None

        # Decrypt engine key
        enc_bytes = base64.b64decode(vault_b64.encode("ascii"))
        engine_key = _decrypt_vault(enc_bytes, key)

        days_left = max(0, (expires_at - now).days)
        return {
            "active": True,
            "offline_mode": True,
            "license_key": key,
            "expires_at": expires_at_str,
            "days_remaining": days_left,
            "machine_id": current_machine,
            "engine_key": engine_key
        }
    except Exception:
        return None


def _save_offline_lease(license_key, expires_at_str, engine_key_bytes, machine_id=None):
    """Store cryptographically signed 30-day offline pass bound to this PC."""
    try:
        if machine_id is None:
            machine_id = get_machine_fingerprint()
        enc_bytes = _encrypt_vault(engine_key_bytes, license_key)
        vault_b64 = base64.b64encode(enc_bytes).decode("ascii")
        sig = _compute_signature(license_key, expires_at_str, machine_id)

        payload = {
            "key": license_key,
            "expires_at": expires_at_str,
            "machine_id": machine_id,
            "sig": sig,
            "vault": vault_b64,
            "created": datetime.now(timezone.utc).isoformat()
        }
        QgsSettings().setValue(LEASE_KEY, json.dumps(payload))
    except Exception as exc:
        QgsMessageLog.logMessage(f"BuildPro offline lease save failed: {exc}", "BuildPro", Qgis.MessageLevel.Warning)


def verify_license(key=None, force_refresh=False):
    """
    Check license key with 1-PC Lock and Guaranteed Offline Lease.
    1. If offline lease is valid on THIS PC -> Immediate pass, ZERO network needed.
    2. If lease missing/expired -> Checks backend server, verifies 1-PC lock, and refreshes lease.
    """
    global _IN_MEMORY_ENGINE_KEY, _CACHED_LICENSE_DATA

    if key is None:
        key = get_saved_key()
    if not key:
        return False, "No license key found. Please enter your Pro license key."

    # In-memory session check
    if not force_refresh and _CACHED_LICENSE_DATA and _CACHED_LICENSE_DATA.get("active"):
        return True, _CACHED_LICENSE_DATA

    # Developer/Testing bypass
    dev_key = os.environ.get("BUILDPRO_DEV_KEY")
    if dev_key and key == "DEV-PRO-TEST":
        _IN_MEMORY_ENGINE_KEY = dev_key.encode("utf-8")
        _CACHED_LICENSE_DATA = {"active": True, "plan": "dev_test", "days_remaining": 999}
        return True, _CACHED_LICENSE_DATA

    # Check 30-Day Guaranteed Offline Lease first (for this machine)
    if not force_refresh:
        lease = _load_offline_lease()
        if lease and (lease.get("license_key") == key or key in lease.get("license_key", "")):
            _CACHED_LICENSE_DATA = lease
            _IN_MEMORY_ENGINE_KEY = lease["engine_key"]
            return True, lease

    # Online Verification with Render Server (verifying 1-PC Hardware Lock)
    try:
        url = QUrl(f"{BACKEND_URL}/api/verify-license")
        request = QNetworkRequest(url)
        request.setHeader(
            QNetworkRequest.KnownHeaders.ContentTypeHeader,
            "application/json"
        )
        hwid = get_machine_fingerprint()
        hwname = get_machine_name()
        body = QByteArray(json.dumps({
            "license_key": key,
            "machine_id": hwid,
            "machine_name": hwname
        }).encode("utf-8"))
        
        blocking = QgsBlockingNetworkRequest()
        err = blocking.post(request, body)
        reply = blocking.reply()
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        raw_content = bytes(reply.content())

        data = {}
        if raw_content:
            try:
                data = json.loads(raw_content.decode("utf-8", errors="ignore"))
            except Exception:
                data = {}

        # True network / connection error (no valid HTTP JSON response received)
        if err != QgsBlockingNetworkRequest.ErrorCode.NoError and not data:
            # If network error occurs BUT an offline lease exists, gracefully fall back to lease!
            lease = _load_offline_lease()
            if lease and (lease.get("license_key") == key or key in lease.get("license_key", "")):
                _CACHED_LICENSE_DATA = lease
                _IN_MEMORY_ENGINE_KEY = lease["engine_key"]
                return True, lease
            return False, f"Server unreachable: {blocking.errorMessage()}"

        if status == 200 and data.get("active"):
            _CACHED_LICENSE_DATA = data
            engine_key = data.get("engine_key")
            if engine_key:
                raw_engine = engine_key.encode("utf-8") if isinstance(engine_key, str) else engine_key
                _IN_MEMORY_ENGINE_KEY = raw_engine
                # Save the hardware-bound offline pass!
                expires_at = data.get("expires_at", (datetime.now(timezone.utc) + timedelta(days=31)).isoformat())
                _save_offline_lease(key, expires_at, raw_engine, hwid)

            return True, data
        else:
            _IN_MEMORY_ENGINE_KEY = None
            _CACHED_LICENSE_DATA = None
            QgsSettings().remove(LEASE_KEY)
            return False, data.get("error", "License invalid or expired.")

    except Exception as e:
        # Fallback to offline lease on exception
        lease = _load_offline_lease()
        if lease and (lease.get("license_key") == key or key in lease.get("license_key", "")):
            _CACHED_LICENSE_DATA = lease
            _IN_MEMORY_ENGINE_KEY = lease["engine_key"]
            return True, lease
        return False, f"License verification error: {e}"


def deactivate_license(key=None):
    """
    Deactivates the license from this machine on the server,
    wiping the local offline lease so the license can be activated on another PC.
    """
    global _IN_MEMORY_ENGINE_KEY, _CACHED_LICENSE_DATA

    if key is None:
        key = get_saved_key()
    if not key:
        clear_key()
        return True, "No saved license to deactivate."

    machine_id = get_machine_fingerprint()

    try:
        url = QUrl(f"{BACKEND_URL}/api/deactivate-license")
        request = QNetworkRequest(url)
        request.setHeader(
            QNetworkRequest.KnownHeaders.ContentTypeHeader,
            "application/json"
        )
        payload = json.dumps({
            "license_key": key,
            "machine_id": machine_id
        })
        body = QByteArray(payload.encode("utf-8"))

        blocking = QgsBlockingNetworkRequest()
        err = blocking.post(request, body)
        reply = blocking.reply()
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        raw_content = bytes(reply.content())

        data = {}
        if raw_content:
            try:
                data = json.loads(raw_content.decode("utf-8", errors="ignore"))
            except Exception:
                data = {}

        if err != QgsBlockingNetworkRequest.ErrorCode.NoError and not data:
            return False, f"Server unreachable: {blocking.errorMessage()}"

        if status == 200 and data.get("success"):
            clear_key()
            return True, data.get("message", "License successfully deactivated.")
        else:
            return False, data.get("error", "Failed to deactivate license on server.")

    except Exception as e:
        return False, f"Deactivation error: {e}"


def get_engine_key():
    """
    Retrieves the cryptographic decryption key directly from memory.
    If not in RAM, unlocks using offline lease or server handshake.
    """
    global _IN_MEMORY_ENGINE_KEY
    if _IN_MEMORY_ENGINE_KEY:
        return _IN_MEMORY_ENGINE_KEY

    # Check dev environment variable
    dev_key = os.environ.get("BUILDPRO_DEV_KEY")
    if dev_key:
        _IN_MEMORY_ENGINE_KEY = dev_key.encode("utf-8")
        return _IN_MEMORY_ENGINE_KEY

    ok, data = verify_license()
    if ok and _IN_MEMORY_ENGINE_KEY:
        return _IN_MEMORY_ENGINE_KEY

    return None


def is_pro(key=None):
    """Quick boolean check — used to gate UI elements."""
    ok, _ = verify_license(key)
    return ok
