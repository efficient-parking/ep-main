import argparse
import getpass
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
from contextlib import contextmanager
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from http import HTTPStatus
from pathlib import Path
from queue import Full, Queue
from threading import Thread
from urllib.parse import urlsplit


# SQLite storage and account sessions


PASSWORD_ROUNDS = 600_000
SESSION_SECONDS = 8 * 60 * 60
INVITE_SECONDS = 24 * 60 * 60
INVITE_RESEND_SECONDS = 120
LOGIN_WINDOW = 5 * 60
LOGIN_ATTEMPTS = 5
PASSAGE_DELAY = 10
PLATE_PATTERN = re.compile(r"[A-Z]{2}[0-9]{3}[A-Z]{2}", re.ASCII)


def normalize_plate(value):
    return re.sub(r"[\s-]+", "", value.strip()).upper() if isinstance(value, str) else ""


def parse_email(value):
    if not isinstance(value, str):
        return None
    address = value.strip()
    if not address.isascii() or not 1 <= len(address) <= 254 or any(c.isspace() for c in address):
        return None
    try:
        parsed = Address(addr_spec=address)
    except (HeaderParseError, ValueError):
        return None
    return address if parsed.addr_spec == address and parsed.username and "." in parsed.domain else None


def password_digest(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PASSWORD_ROUNDS)


def token_digest(token):
    return hashlib.sha256(token.encode()).digest()


class ParkingDatabase:
    def __init__(self, path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.touch(mode=0o600, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    id INTEGER PRIMARY KEY,
                    plate TEXT NOT NULL UNIQUE,
                    salt BLOB NOT NULL,
                    password_hash BLOB NOT NULL,
                    login_attempts INTEGER NOT NULL DEFAULT 0,
                    login_window INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash BLOB PRIMARY KEY,
                    account_id INTEGER NOT NULL REFERENCES accounts(id),
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS invites (
                    plate TEXT PRIMARY KEY,
                    token_hash BLOB NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS plate_contacts (
                    plate TEXT PRIMARY KEY,
                    email TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS stays (
                    id INTEGER PRIMARY KEY,
                    account_id INTEGER NOT NULL REFERENCES accounts(id),
                    parking TEXT NOT NULL,
                    entry_at INTEGER NOT NULL,
                    exit_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS stays_by_account ON stays(account_id, id);
                CREATE UNIQUE INDEX IF NOT EXISTS one_open_stay
                ON stays(account_id) WHERE exit_at IS NULL;
            """)

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute("PRAGMA foreign_keys = ON")
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def authorize_plate(self, plate, email):
        plate = normalize_plate(plate)
        if not PLATE_PATTERN.fullmatch(plate):
            raise ValueError("Usa una targa italiana nel formato AA123AA.")
        email = parse_email(email)
        if email is None:
            raise ValueError("Indirizzo email non valido.")
        with self.connect(write=True) as db:
            if db.execute("SELECT 1 FROM accounts WHERE plate = ?", (plate,)).fetchone():
                raise ValueError("La targa è già associata a un account.")
            previous = db.execute("SELECT email FROM plate_contacts WHERE plate = ?", (plate,)).fetchone()
            if previous and previous["email"] == email:
                return
            db.execute("""
                INSERT INTO plate_contacts (plate, email) VALUES (?, ?)
                ON CONFLICT(plate) DO UPDATE SET email = excluded.email
            """, (plate, email))
            db.execute("DELETE FROM invites WHERE plate = ?", (plate,))

    def issue_invite(self, plate, requested_email):
        with self.connect(write=True) as db:
            contact = db.execute("""
                SELECT plate_contacts.email, invites.expires_at
                FROM plate_contacts
                LEFT JOIN invites USING (plate)
                WHERE plate_contacts.plate = ?
                  AND NOT EXISTS (SELECT 1 FROM accounts WHERE accounts.plate = plate_contacts.plate)
            """, (plate,)).fetchone()
            if not contact or contact["email"].casefold() != requested_email.casefold():
                return None
            now = int(time.time())
            expiry = contact["expires_at"]
            if expiry and expiry - INVITE_SECONDS + INVITE_RESEND_SECONDS > now:
                return None
            code = secrets.token_urlsafe(24)
            db.execute("DELETE FROM invites WHERE expires_at <= ?", (now,))
            db.execute("""
                INSERT INTO invites (plate, token_hash, expires_at) VALUES (?, ?, ?)
                ON CONFLICT(plate) DO UPDATE SET
                    token_hash = excluded.token_hash, expires_at = excluded.expires_at
            """, (plate, token_digest(code), now + INVITE_SECONDS))
        return contact["email"], code

    def revoke_invite(self, plate, code):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM invites WHERE plate = ? AND token_hash = ?", (
                plate, token_digest(code),
            ))

    def register(self, plate, password, code):
        invite = (plate, token_digest(code))
        match = "plate = ? AND token_hash = ? AND expires_at > ?"
        with self.connect() as db:
            if not db.execute(f"SELECT 1 FROM invites WHERE {match}", (
                *invite, int(time.time()),
            )).fetchone():
                return False

        salt = secrets.token_bytes(16)
        digest = password_digest(password, salt)
        with self.connect(write=True) as db:
            # Consume the invite and create the account in the same transaction.
            if not db.execute(f"DELETE FROM invites WHERE {match}", (
                *invite, int(time.time()),
            )).rowcount:
                return False
            db.execute("INSERT INTO accounts (plate, salt, password_hash) VALUES (?, ?, ?)", (
                plate, salt, digest,
            ))
        return True

    def set_password(self, plate, password):
        plate = normalize_plate(plate)
        if not PLATE_PATTERN.fullmatch(plate):
            raise ValueError("Usa una targa italiana nel formato AA123AA.")
        if not 12 <= len(password) <= 128:
            raise ValueError("La password deve avere da 12 a 128 caratteri.")
        salt = secrets.token_bytes(16)
        digest = password_digest(password, salt)
        with self.connect(write=True) as db:
            account = db.execute("SELECT id FROM accounts WHERE plate = ?", (plate,)).fetchone()
            if not account:
                raise ValueError("La targa non è associata a un account.")
            db.execute("""
                UPDATE accounts SET salt = ?, password_hash = ?, login_attempts = 0, login_window = 0
                WHERE id = ?
            """, (salt, digest, account["id"]))
            db.execute("DELETE FROM sessions WHERE account_id = ?", (account["id"],))

    def login(self, plate, password):
        now = int(time.time())
        with self.connect(write=True) as db:
            account = db.execute("SELECT * FROM accounts WHERE plate = ?", (plate,)).fetchone()
            if account:
                window = account["login_window"]
                attempts = account["login_attempts"]
                if now >= window + LOGIN_WINDOW:
                    window, attempts = now, 0
                if attempts >= LOGIN_ATTEMPTS:
                    return None
                db.execute(
                    "UPDATE accounts SET login_window = ?, login_attempts = ? WHERE id = ?",
                    (window, attempts + 1, account["id"]),
                )

        salt = account["salt"] if account else bytes(16)
        digest = password_digest(password, salt)
        if not account or not hmac.compare_digest(account["password_hash"], digest):
            return None

        token = secrets.token_urlsafe(32)
        with self.connect(write=True) as db:
            # A password reset may have happened while the password was being checked.
            result = db.execute("""
                UPDATE accounts SET login_attempts = 0, login_window = 0
                WHERE id = ? AND password_hash = ?
            """, (account["id"], digest))
            if not result.rowcount:
                return None
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            db.execute("INSERT INTO sessions VALUES (?, ?, ?)", (
                token_digest(token), account["id"], now + SESSION_SECONDS,
            ))
        return token

    def logout(self, token):
        with self.connect() as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_digest(token),))

    def account_summary(self, token):
        with self.connect() as db:
            record = db.execute("""
                SELECT accounts.plate, stays.parking, stays.entry_at, stays.exit_at
                FROM sessions
                JOIN accounts ON accounts.id = sessions.account_id
                LEFT JOIN stays ON stays.id = (
                    SELECT id FROM stays WHERE account_id = accounts.id ORDER BY id DESC LIMIT 1
                )
                WHERE sessions.token_hash = ? AND sessions.expires_at > ?
            """, (token_digest(token), int(time.time()))).fetchone()
        return dict(record) if record else None

    def record_passage(self, plate, parking):
        now = int(time.time())
        with self.connect(write=True) as db:
            account = db.execute("SELECT id FROM accounts WHERE plate = ?", (plate,)).fetchone()
            if not account:
                return None
            account_id = account["id"]
            last_stay = db.execute("""
                SELECT id, entry_at, exit_at FROM stays WHERE account_id = ?
                ORDER BY id DESC LIMIT 1
            """, (account_id,)).fetchone()
            if last_stay:
                last_passage = last_stay["exit_at"] or last_stay["entry_at"]
                if now - last_passage < PASSAGE_DELAY:
                    return None
                if last_stay["exit_at"] is None:
                    db.execute("UPDATE stays SET exit_at = ? WHERE id = ?", (now, last_stay["id"]))
                    return "exit"
            db.execute("INSERT INTO stays (account_id, parking, entry_at) VALUES (?, ?, ?)", (
                account_id, parking, now,
            ))
            return "entry"


# Registration email


def registration_mailer(database):
    host = os.environ.get("EP_SMTP_HOST")
    sender = parse_email(os.environ.get("EP_SMTP_FROM"))
    user = os.environ.get("EP_SMTP_USERNAME")
    password = os.environ.get("EP_SMTP_PASSWORD")
    port = int(os.environ.get("EP_SMTP_PORT", "587"))
    if not host or not sender or bool(user) != bool(password) or not 1 <= port <= 65535:
        raise ValueError("Imposta host, porta, mittente e credenziali SMTP validi.")

    tls = ssl.create_default_context()

    def send_code(address, code):
        message = EmailMessage()
        message["From"] = sender
        message["To"] = address
        message["Subject"] = "Efficient Parking | Codice di registrazione"
        message.set_content(
            f"Il tuo codice per registrarti su Efficient Parking è:\n\n{code}\n\n"
            "Il codice si può usare una sola volta e scade dopo 24 ore. "
            "Se non hai richiesto la registrazione, puoi ignorare questa email."
        )
        if port == 465:
            connection = smtplib.SMTP_SSL(host, port, context=tls, timeout=8)
        else:
            connection = smtplib.SMTP(host, port, timeout=8)
        with connection as smtp:
            if port != 465:
                smtp.starttls(context=tls)
            if user:
                smtp.login(user, password)
            smtp.send_message(message)

    return start_mail_worker(database, send_code)


def start_mail_worker(database, send_code):
    requests = Queue(maxsize=16)

    def deliver():
        while True:
            plate, requested_email = requests.get()
            try:
                invite = database.issue_invite(plate, requested_email)
                if invite is not None:
                    address, code = invite
                    try:
                        send_code(address, code)
                    except (smtplib.SMTPException, OSError):
                        database.revoke_invite(plate, code)
                        logging.error("Invio del codice non riuscito. Verifica la configurazione SMTP.")
            except sqlite3.Error:
                logging.error("Richiesta del codice non riuscita. Verifica il database locale.")
            finally:
                requests.task_done()

    Thread(target=deliver, name="registration-mail", daemon=True).start()
    return requests.put_nowait


# Web API


TOKEN_PATTERN = re.compile(r"Bearer ([A-Za-z0-9_-]{43})")
INVITE_PATTERN = re.compile(r"[A-Za-z0-9_-]{32}")
MAX_BODY_SIZE = 2048


def create_api(database, site_origin, request_code=None):
    def application(environ, start_response):
        origin = environ.get("HTTP_ORIGIN")
        method = environ["REQUEST_METHOD"]
        path = environ["PATH_INFO"]

        def respond(status, data=None):
            headers = [
                ("Cache-Control", "no-store"),
                ("Vary", "Origin"),
                ("X-Content-Type-Options", "nosniff"),
            ]
            body = b""
            if status != HTTPStatus.NO_CONTENT:
                body = json.dumps(data if data is not None else {}).encode()
                headers.extend([
                    ("Content-Length", str(len(body))),
                    ("Content-Type", "application/json"),
                ])
            if origin == site_origin:
                headers.append(("Access-Control-Allow-Origin", site_origin))
                if method == "OPTIONS":
                    headers.extend([
                        ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
                        ("Access-Control-Allow-Headers", "Authorization, Content-Type"),
                    ])
            start_response(f"{status.value} {status.phrase}", headers)
            return [body] if body else []

        if origin is not None and origin != site_origin:
            return respond(HTTPStatus.FORBIDDEN)

        routes = {
            "/registration-code": "POST", "/register": "POST", "/login": "POST",
            "/account": "GET", "/logout": "POST",
        }
        if path not in routes:
            return respond(HTTPStatus.NOT_FOUND)
        if method == "OPTIONS":
            return respond(HTTPStatus.NO_CONTENT)
        if method != routes[path]:
            return respond(HTTPStatus.METHOD_NOT_ALLOWED)

        if path == "/registration-code":
            data = read_json(environ) or {}
            plate = normalize_plate(data.get("plate"))
            email = parse_email(data.get("email"))
            if not PLATE_PATTERN.fullmatch(plate) or email is None:
                return respond(HTTPStatus.BAD_REQUEST)
            if request_code is None:
                return respond(HTTPStatus.SERVICE_UNAVAILABLE)
            try:
                request_code((plate, email))
            except Full:
                return respond(HTTPStatus.SERVICE_UNAVAILABLE)
            return respond(HTTPStatus.ACCEPTED)

        if path in ("/register", "/login"):
            data = read_json(environ)
            credentials = read_credentials(data, minimum=12 if path == "/register" else 1)
            if credentials is None:
                return respond(HTTPStatus.BAD_REQUEST)
            if path == "/register":
                code = data.get("code")
                if not isinstance(code, str) or not INVITE_PATTERN.fullmatch(code.strip()):
                    return respond(HTTPStatus.BAD_REQUEST)
                if not database.register(*credentials, code.strip()):
                    return respond(HTTPStatus.FORBIDDEN)
                return respond(HTTPStatus.NO_CONTENT)
            token = database.login(*credentials)
            if token is None:
                return respond(HTTPStatus.UNAUTHORIZED)
            return respond(HTTPStatus.OK, {"token": token})

        authorization = TOKEN_PATTERN.fullmatch(environ.get("HTTP_AUTHORIZATION", ""))
        if authorization is None:
            return respond(HTTPStatus.UNAUTHORIZED)
        token = authorization.group(1)
        if path == "/logout":
            database.logout(token)
            return respond(HTTPStatus.NO_CONTENT)

        account = database.account_summary(token)
        if account is None:
            return respond(HTTPStatus.UNAUTHORIZED)
        return respond(HTTPStatus.OK, account)

    return application


def read_json(environ):
    if environ.get("CONTENT_TYPE", "").split(";", 1)[0].strip().lower() != "application/json":
        return None
    try:
        size = int(environ.get("CONTENT_LENGTH", ""))
        if not 0 < size <= MAX_BODY_SIZE:
            return None
        data = json.loads(environ["wsgi.input"].read(size))
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def read_credentials(data, minimum):
    if data is None:
        return None
    plate = normalize_plate(data.get("plate"))
    password = data.get("password")
    if not PLATE_PATTERN.fullmatch(plate) or not isinstance(password, str):
        return None
    if not minimum <= len(password) <= 128:
        return None
    try:
        password.encode()
    except UnicodeEncodeError:
        return None
    return plate, password


# Camera and plate recognition


CAPTURE_SIZE = (640, 480)


def read_plate(gray, cv2, pytesseract):
    smoothed = cv2.bilateralFilter(gray, 11, 17, 17)
    edges = cv2.Canny(smoothed, 30, 200)
    contours, _ = cv2.findContours(edges, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    candidates = sorted(contours, key=cv2.contourArea, reverse=True)[:10]
    for contour in candidates:
        perimeter = cv2.arcLength(contour, True)
        corners = cv2.approxPolyDP(contour, 0.018 * perimeter, True)
        if len(corners) != 4:
            continue
        x, y, width, height = cv2.boundingRect(corners)
        if height < 12 or not 1.5 <= width / height <= 7:
            continue
        image = gray[y:y + height, x:x + width].copy()
        text = pytesseract.image_to_string(
            image, config="--psm 7 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        )
        plate = normalize_plate(text)
        if PLATE_PATTERN.fullmatch(plate):
            return plate
    return None


def run_camera(database, parking):
    import cv2
    import pytesseract
    from picamera2 import Picamera2

    width, height = CAPTURE_SIZE
    camera = Picamera2()
    seen = {}
    previous_plate = None
    try:
        camera.configure(camera.create_video_configuration(
            main={"size": CAPTURE_SIZE, "format": "YUV420"}
        ))
        camera.start()
        while True:
            gray = camera.capture_array("main")[:height, :width]
            plate = read_plate(gray, cv2, pytesseract)
            now = time.monotonic()
            seen = {key: stamp for key, stamp in seen.items() if now - stamp < PASSAGE_DELAY}
            if plate and plate == previous_plate and plate not in seen:
                passage = database.record_passage(plate, parking)
                if passage:
                    print(f"Transito registrato: {passage}", flush=True)
                seen[plate] = now
            elif plate in seen:
                seen[plate] = now
            previous_plate = plate
    finally:
        camera.close()


# Command-line interface


def site_origin(value):
    try:
        url = urlsplit(value)
        if url.port is not None and not 0 < url.port <= 65535:
            raise ValueError()
    except ValueError:
        raise argparse.ArgumentTypeError("Origine del sito non valida.") from None
    loopback = url.hostname in ("localhost", "127.0.0.1", "::1")
    if (
        not value.isascii()
        or any(char.isspace() for char in value)
        or value != f"{url.scheme}://{url.netloc}"
        or not url.hostname
        or url.username is not None
        or (url.scheme != "https" and not (loopback and url.scheme == "http"))
    ):
        raise argparse.ArgumentTypeError("Usa l’origine HTTPS del sito, senza percorso.")
    return value


def main():
    parser = argparse.ArgumentParser(description="Efficient Parking sul Raspberry Pi")
    parser.add_argument("--db", default=os.environ.get(
        "EP_DATABASE", str(Path.home() / ".local/share/efficient-parking/parking.sqlite3")
    ))
    commands = parser.add_subparsers(dest="command", required=True)
    authorize = commands.add_parser("authorize-plate")
    authorize.add_argument("plate")
    authorize.add_argument("email")
    commands.add_parser("set-password").add_argument("plate")
    camera = commands.add_parser("camera")
    camera.add_argument("--parking", default="Park Fogazzaro")
    api = commands.add_parser("serve")
    api.add_argument("--origin", type=site_origin, default="https://efficient-parking.github.io")
    api.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    if args.command == "authorize-plate":
        try:
            ParkingDatabase(args.db).authorize_plate(args.plate, args.email)
        except ValueError as error:
            parser.error(str(error))
        print("Indirizzo associato alla targa.")
    elif args.command == "set-password":
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Conferma password: "):
            parser.error("Le password non coincidono.")
        database = ParkingDatabase(args.db)
        try:
            database.set_password(args.plate, password)
        except ValueError as error:
            parser.error(str(error))
        print("Account aggiornato.")
    elif args.command == "camera":
        run_camera(ParkingDatabase(args.db), args.parking)
    else:
        from waitress import serve

        database = ParkingDatabase(args.db)
        request_code = None
        if os.environ.get("EP_SMTP_HOST"):
            try:
                request_code = registration_mailer(database)
            except ValueError as error:
                parser.error(str(error))
        application = create_api(database, args.origin, request_code)
        print(f"API in ascolto su 127.0.0.1:{args.port}", flush=True)
        serve(application, host="127.0.0.1", port=args.port, max_request_body_size=2048)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
