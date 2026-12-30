#!/usr/bin/env python3
"""
signlib.py — signs the text files of the zone-data site (ECDSA P-256, SHA-256). A signed file has TWO lines: line 1 the compact JSON, line 2 the
signature (base64 of the DER signature over the exact bytes of line 1). The app verifies it with SignedText.java and the matching PUBLIC key.
Uses the Python package "cryptography" when it is installed, otherwise the openssl command.
"""
import base64, os, subprocess, tempfile

def sign(private_pem_path, payload):
    data = payload.encode('utf-8') if isinstance(payload, str) else payload
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = serialization.load_pem_private_key(open(private_pem_path, 'rb').read(), password=None)
        return base64.b64encode(key.sign(data, ec.ECDSA(hashes.SHA256()))).decode()
    except ImportError:
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(data); name = f.name
        try:
            der = subprocess.check_output(['openssl', 'dgst', '-sha256', '-sign', private_pem_path, name])
        finally:
            os.unlink(name)
        return base64.b64encode(der).decode()

def signed_text(json_text, private_pem_path):
    assert '\n' not in json_text
    return json_text + '\n' + sign(private_pem_path, json_text) + '\n'

def public_key_b64(private_pem_path):
    """the PUBLIC key as base64 of the X.509 SubjectPublicKeyInfo DER, the form the app stores"""
    try:
        from cryptography.hazmat.primitives import serialization
        key = serialization.load_pem_private_key(open(private_pem_path, 'rb').read(), password=None)
        der = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    except ImportError:
        der = subprocess.check_output(['openssl', 'ec', '-in', private_pem_path, '-pubout', '-outform', 'DER'], stderr=subprocess.DEVNULL)
    return base64.b64encode(der).decode()
