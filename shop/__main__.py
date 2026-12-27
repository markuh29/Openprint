"""python -m shop                 start the shop and the admin
python -m shop dev             the same for development: no admin login on this computer
python -m shop admin <e-mail>   create an admin account, or give an existing one a new password"""
import getpass
import sys

from .app import main


def make_admin(email: str) -> int:
    from . import accounts
    from .app import shop_db
    first = getpass.getpass(f"Passwort für {email} (mind. {accounts.MIN_PASSWORD} Zeichen): ")
    if getpass.getpass("Nochmals: ") != first:
        print("Die beiden Eingaben sind verschieden.")
        return 1
    with shop_db() as conn:
        try:
            row = conn.execute("SELECT * FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
            if row is None:
                accounts.create(conn, email, email.split("@")[0], first, "admin")
            else:
                accounts.set_password(conn, row["id"], first)
                accounts.admin_update(conn, row["id"], {"role": "admin", "active": True}, "Kommandozeile")
        except accounts.ShopError as exc:
            print(exc)
            return 1
    print(f"{email} ist Admin. Die Admin-Seiten brauchen jetzt eine Anmeldung.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    elif sys.argv[1:] == ["dev"]:
        main(dev=True)
    elif len(sys.argv) == 3 and sys.argv[1] == "admin":
        sys.exit(make_admin(sys.argv[2]))
    else:
        print(__doc__)
        sys.exit(2)
