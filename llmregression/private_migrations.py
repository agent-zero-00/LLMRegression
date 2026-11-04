"""Windows operator-bound DPAPI migration credentials, separate from runtime .env."""
from __future__ import annotations

import base64
import ctypes
import json
import os
from pathlib import Path

from .data import ValidationError, strict_json_loads
from .logging_utils import get_logger

logger = get_logger(__name__)


class _Blob(ctypes.Structure):
    _fields_ = [('size', ctypes.c_ulong), ('data', ctypes.POINTER(ctypes.c_ubyte))]


def _crypt(data: bytes, decrypt=False):
    if os.name != 'nt':
        raise ValidationError('Migration credential protection requires Windows DPAPI under the operator account')
    if not 1 <= len(data) <= 16384:
        raise ValidationError('Migration credential document exceeds the supported size')
    buffer = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = _Blob()
    library = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        function = library.CryptUnprotectData
        function.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_Blob)]
        arguments = (ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result))
    else:
        function = library.CryptProtectData
        function.argtypes = [ctypes.POINTER(_Blob), ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_Blob)]
        arguments = (ctypes.byref(source), 'LLMRegression migrations', None, None, None, 1, ctypes.byref(result))
    function.restype = ctypes.c_int
    if not function(*arguments):
        raise ValidationError('Windows could not protect/unprotect migration credentials for this operator')
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(ctypes.cast(result.data, ctypes.c_void_p))


def _validated(values):
    keys = {'MIGRATION_DATABASE_URL', 'MIGRATION_DATABASE_PASSWORD'}
    if not isinstance(values, dict) or set(values) != keys or any(not isinstance(v, str) or not v for v in values.values()):
        raise ValidationError('Private migration credential fields are invalid; values omitted')
    return values


def load(path: Path):
    if path.stat().st_size > 32768:
        raise ValidationError('Private migration file is too large')
    envelope = strict_json_loads(path.read_text(encoding='utf-8'), 'private migration file')
    if (not isinstance(envelope, dict) or set(envelope) != {'version', 'protection', 'ciphertext'}
            or type(envelope['version']) is not int or envelope['version'] != 1
            or envelope['protection'] != 'windows_current_user_dpapi' or not isinstance(envelope['ciphertext'], str)):
        raise ValidationError('Private migration protection is invalid')
    try:
        payload = _crypt(base64.b64decode(envelope['ciphertext'], validate=True), decrypt=True)
        return _validated(strict_json_loads(payload.decode('utf-8'), 'protected migration fields'))
    except (ValueError, UnicodeError):
        raise ValidationError('Private migration file cannot be opened safely; values omitted') from None


def save(path: Path, values, root: Path):
    path = path.resolve()
    if (path.is_relative_to(root.resolve()) or any(part.lower().startswith('onedrive') for part in path.parts)):
        raise ValidationError('Store protected migration credentials outside the project and OneDrive')
    values = _validated(values)
    if path.exists():
        if load(path) != values:
            raise ValidationError('Existing migration credential file differs; it was not overwritten')
        return
    protected = _crypt(json.dumps(values).encode('utf-8'))
    envelope = dict(version=1, protection='windows_current_user_dpapi', ciphertext=base64.b64encode(protected).decode('ascii'))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as output:
        output.write(json.dumps(envelope)+'\n')
        output.flush()
        os.fsync(output.fileno())
    if load(path) != values:
        raise ValidationError('Protected migration credential roundtrip failed; runtime settings were not changed')
    logger.info('Operator-bound migration credentials protected outside the project; values omitted')
