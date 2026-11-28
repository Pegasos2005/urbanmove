"""Tabla `urbanmove-identity` (clave `pk`).

Dos tipos de ítem, escritos en una única transacción para garantizar email único:
- `USER#<user_id>`: credenciales y rol.
- `EMAIL#<email>`: índice de unicidad que apunta al user_id.
"""

import hashlib
import hmac
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from botocore.exceptions import ClientError

from urbanmove_common.dynamo import is_condition_failure

PBKDF2_ITERATIONS = 200_000


class EmailAlreadyRegistered(Exception):
    pass


@dataclass
class Credentials:
    user_id: str
    email: str
    name: str
    role: str
    password_hash: str
    created_at: str


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    _, iterations, salt_hex, digest_hex = stored.split("$")
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt_hex), int(iterations)
    )
    return hmac.compare_digest(digest.hex(), digest_hex)


class IdentityRepository:
    def __init__(self, table) -> None:
        self.table = table
        self.client = table.meta.client

    def create(self, email: str, name: str, password: str, role: str) -> Credentials:
        email = email.lower()
        creds = Credentials(
            user_id=str(uuid.uuid4()),
            email=email,
            name=name,
            role=role,
            password_hash=hash_password(password),
            created_at=datetime.now(UTC).isoformat(),
        )
        try:
            self.client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": self.table.name,
                            "Item": {"pk": f"EMAIL#{email}", "user_id": creds.user_id},
                            "ConditionExpression": "attribute_not_exists(pk)",
                        }
                    },
                    {
                        "Put": {
                            "TableName": self.table.name,
                            "Item": {"pk": f"USER#{creds.user_id}", **asdict(creds)},
                            "ConditionExpression": "attribute_not_exists(pk)",
                        }
                    },
                ]
            )
        except ClientError as exc:
            if is_condition_failure(exc):
                raise EmailAlreadyRegistered(email) from exc
            raise
        return creds

    def get(self, user_id: str) -> Credentials | None:
        item = self.table.get_item(Key={"pk": f"USER#{user_id}"}).get("Item")
        if not item:
            return None
        return Credentials(**{k: item[k] for k in Credentials.__dataclass_fields__})

    def get_by_email(self, email: str) -> Credentials | None:
        ref = self.table.get_item(Key={"pk": f"EMAIL#{email.lower()}"}).get("Item")
        return self.get(ref["user_id"]) if ref else None

    def ping(self) -> None:
        self.table.load()
