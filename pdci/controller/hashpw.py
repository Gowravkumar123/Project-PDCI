"""Generate a PBKDF2 hash for PDCI_ADMIN_PASSWORD_HASH.

    python -m pdci.controller.hashpw             # prompts (hidden input)
    python -m pdci.controller.hashpw "my pass"   # from an argument

Put the printed value in PDCI_ADMIN_PASSWORD_HASH so the plaintext password is
never stored in your environment or .env.
"""

from __future__ import annotations

import getpass
import sys

from .security import hash_password


def main() -> None:
    if len(sys.argv) > 1:
        password = sys.argv[1]
    else:
        password = getpass.getpass("Admin password: ")
        if password != getpass.getpass("Confirm: "):
            print("passwords do not match", file=sys.stderr)
            raise SystemExit(1)
    if not password:
        print("empty password", file=sys.stderr)
        raise SystemExit(1)
    print(hash_password(password))


if __name__ == "__main__":
    main()
