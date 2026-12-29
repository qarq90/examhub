"""Replaces the old reversible student passwords with proper hashes.

Run it once per database: python upgrade_passwords.py
Students keep their passwords. This can't be undone, and running it again changes nothing.
"""
import os

import psycopg2
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash

# What the old Caesar cipher used, kept only so its passwords can be read one last time.
OLD_CHARACTERS = 'ABCDEFGHIJKMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz1234567890/+-*()!@#$%^& .`~<>,:;\'"?{}[]|'
OLD_SHIFT = 16


def decode(text):
    return "".join(
        OLD_CHARACTERS[(OLD_CHARACTERS.index(char) - OLD_SHIFT) % len(OLD_CHARACTERS)]
        if char in OLD_CHARACTERS else char
        for char in text
    )


def upgrade(conn):
    # One transaction: either every password is upgraded or none are.
    with conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE students ALTER COLUMN student_password TYPE TEXT")
        cur.execute("SELECT student_id, student_password FROM students FOR UPDATE")
        old = [row for row in cur.fetchall() if row[1] and not row[1].startswith(("scrypt:", "pbkdf2:"))]
        for student_id, password in old:
            cur.execute(
                "UPDATE students SET student_password = %s WHERE student_id = %s",
                (generate_password_hash(decode(password)), student_id),
            )
    return len(old)


if __name__ == "__main__":
    load_dotenv()
    connection = psycopg2.connect(os.environ["DATABASE_URL"])
    try:
        print(f"Upgraded {upgrade(connection)} password(s).")
    finally:
        connection.close()
