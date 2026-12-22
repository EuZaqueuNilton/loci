"""Secret Service adapter. Values never enter records, arguments, or diagnostics."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import subprocess
import sys


APPLICATION = "loci"
# Label used before 0.2; still read so existing credentials keep working.
EARLY_APPLICATION = "codex-knowledge"


class VaultError(ValueError):
    pass


def validate_secret_id(identifier):
    if not isinstance(identifier, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:-]{0,200}", identifier):
        raise VaultError("Invalid credential id.")
    return identifier


class Redactor:
    """Streaming redaction, including secrets split between subprocess output chunks."""

    def __init__(self, values):
        self.values = sorted({v.encode() for v in values if v}, key=len, reverse=True)
        self.window = max((len(v) for v in self.values), default=1)
        self.pending = b""

    def feed(self, data, final=False):
        self.pending += data
        end = len(self.pending) if final else max(0, len(self.pending) - self.window + 1)
        output = bytearray()
        pos = 0
        while pos < end:
            match = next((v for v in self.values if self.pending.startswith(v, pos)), None)
            if match:
                output.extend(b"[REDACTED]")
                pos += len(match)
            else:
                output.append(self.pending[pos])
                pos += 1
        self.pending = self.pending[pos:]
        return bytes(output)


class Vault:
    def __init__(self, root):
        resolved = str(Path(root).expanduser().resolve())
        self.namespace = hashlib.sha256(resolved.encode()).hexdigest()[:24]

    def _attributes(self, identifier, application=APPLICATION):
        return ["application", application, "profile", self.namespace,
                "key", validate_secret_id(identifier)]

    def _call(self, args, data=None):
        executable = shutil.which("secret-tool")
        if not executable:
            raise VaultError("secret-tool is not installed; nothing was stored in plain text.")
        try:
            result = subprocess.run([executable, *args], input=data, capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            raise VaultError("Vault unavailable, locked or not answering; operation not confirmed.") from None
        if result.returncode:
            raise VaultError("Vault locked or unavailable, or credential missing; operation not confirmed.")
        return result.stdout

    def exists(self, identifier) -> bool:
        executable = shutil.which("secret-tool")
        if not executable:
            return False
        for application in (APPLICATION, EARLY_APPLICATION):
            try:
                result = subprocess.run([executable, "lookup", *self._attributes(identifier, application)],
                                        capture_output=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                return False
            if result.returncode == 0 and result.stdout.strip():
                return True
        return False

    def set(self, identifier, value):
        if not isinstance(value, str) or not value or "\0" in value:
            raise VaultError("value must be non-empty text without NUL.")
        envelope = base64.b64encode(json.dumps({"version": 1, "value": value}).encode())
        self._call(["store", "--label=Loci secret: " + validate_secret_id(identifier),
                    *self._attributes(identifier)], envelope)

    def _lookup(self, identifier):
        try:
            raw = self._call(["lookup", *self._attributes(identifier)])
        except VaultError:
            raw = self._call(["lookup", *self._attributes(identifier, EARLY_APPLICATION)])
        try:
            data = json.loads(base64.b64decode(raw.strip(), validate=True))
            if data.get("version") != 1 or not isinstance(data.get("value"), str) or not data["value"] or "\0" in data["value"]:
                raise ValueError()
            return data["value"]
        except (ValueError, TypeError, AttributeError):
            raise VaultError("Credential in an unsupported format; value not shown.") from None

    def run(self, mappings, command):
        if not command:
            raise VaultError("Give the command after --.")
        environment = os.environ.copy()
        values, used = [], set()
        for mapping in mappings:
            name, separator, identifier = mapping.partition("=")
            if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name in used or name in {"HOME", "home", "CODEX_HOME", "LOCI_HOME"}:
                raise VaultError("Use --env NAME=id, without repeated names.")
            value = self._lookup(identifier)
            environment[name] = value
            values.append(value)
            used.add(name)
        try:
            child = subprocess.Popen(command, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError:
            raise VaultError("Could not start the command; details omitted to protect credentials.") from None
        try:
            with selectors.DefaultSelector() as selector:
                for stream, destination in ((child.stdout, sys.stdout.buffer), (child.stderr, sys.stderr.buffer)):
                    selector.register(stream, selectors.EVENT_READ, (destination, Redactor(values)))
                while selector.get_map():
                    for key, _ in selector.select():
                        data = os.read(key.fileobj.fileno(), 65536)
                        output, redactor = key.data
                        masked = redactor.feed(data, final=not data)
                        if masked:
                            output.write(masked)
                            output.flush()
                        if not data:
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
            return child.wait()
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            child.stdout.close()
            child.stderr.close()
