"""Encrypted credential storage; the key is kept separately from the database."""

import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.credential import Credential


def _key() -> bytes:
    path = Path(get_settings().credential_key_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        # Publish a complete key atomically: API and worker may start together.
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".key-")
        try:
            with os.fdopen(fd, "wb") as key_file:
                key_file.write(Fernet.generate_key())
            try:
                os.link(name, path)
            except FileExistsError:
                pass
        finally:
            os.unlink(name)
    return path.read_bytes()


class SecretStore:
    def __init__(self, db: Session) -> None:
        self.db = db

    def save(self, credential_ref: str, token: str) -> None:
        if not token or not token.strip():
            raise ValueError("Token cannot be empty")
        encrypted = Fernet(_key()).encrypt(token.encode("utf-8"))
        row = self.db.scalar(
            select(Credential).where(Credential.credential_ref == credential_ref)
        )
        if row is None:
            row = Credential(credential_ref=credential_ref, encrypted_value=encrypted)
            self.db.add(row)
        else:
            row.encrypted_value = encrypted
        self.db.commit()

    def get(self, credential_ref: str) -> str:
        row = self.db.scalar(
            select(Credential).where(Credential.credential_ref == credential_ref)
        )
        if row is None or not row.encrypted_value:
            raise ValueError(
                "No GitLab token saved. Add one on the Resources page, then re-ingest the repository."
            )
        try:
            return Fernet(_key()).decrypt(row.encrypted_value).decode("utf-8")
        except (InvalidToken, ValueError):
            raise ValueError(
                "Cannot decrypt the saved GitLab token. Check the credential key or save a new token on the Resources page."
            ) from None
