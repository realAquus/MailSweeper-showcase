"""Deterministic synthetic mailbox generator.

generate_mailbox(seed=42, count=2000) produces the benchmark mailbox described in
the project blueprint. The inbox category mix is exact:

    PROMO_NEWSLETTER 56 %, OTP_EXPIRED 17 %, AMBIGUOUS_SHOP 11 %,
    INVOICE_RECEIPT 10 %, PROTECTED_HUMAN 4 %, PROTECTED_CRITICAL 2 %

A Sent folder with the owner's own messages is generated in addition, so that
thread detection and contact whitelisting have real input.

Every inbox message carries its ground truth in X-MailSweeper-Truth and
X-MailSweeper-Truth-Detail. Only tests and the benchmark read these headers.
The parser and the rule engine never do.

All addresses use reserved domains (*.example) so no real person or company is
referenced. Output depends only on (seed, count, now): the module never touches
the global random state, and MIME boundaries are set explicitly.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime, formataddr
from pathlib import Path

from app.connectors.mock_backend import MockMailbox
from app.models import Category

REFERENCE_NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
DEFAULT_SEED = 42
DEFAULT_COUNT = 2000
TRUTH_HEADER = "X-MailSweeper-Truth"
TRUTH_DETAIL_HEADER = "X-MailSweeper-Truth-Detail"

OWNER_NAME = "Sam Owner"
OWNER_ADDR = "owner@home.example"

INBOX = "INBOX"
SENT = "Sent"
TRASH = "Trash"
ARCHIVE = "Archive"
FOLDERS: tuple[tuple[str, str | None], ...] = (
    (INBOX, None),
    (SENT, "\\Sent"),
    (ARCHIVE, "\\Archive"),
    (TRASH, "\\Trash"),
)

# Blueprint distribution (per 2,000 messages). Order matters for rounding ties.
DISTRIBUTION: tuple[tuple[Category, int], ...] = (
    (Category.PROMO_NEWSLETTER, 1120),
    (Category.OTP_EXPIRED, 340),
    (Category.AMBIGUOUS_SHOP, 220),
    (Category.INVOICE_RECEIPT, 200),
    (Category.PROTECTED_HUMAN, 80),
    (Category.PROTECTED_CRITICAL, 40),
)

FREEMAIL_DOMAINS = ("freemail.example", "webpost.example", "mailbox-de.example")

_NEWSLETTER_SENDERS: tuple[tuple[str, str], ...] = (
    ("Store Alpha", "newsletter@store-alpha.example"),
    ("Fashion Hub", "deals@fashion-hub.example"),
    ("Tech Daily", "news@techdaily.example"),
    ("Gartenwelt", "angebote@gartenwelt.example"),
    ("Travel Scout", "offers@travelscout.example"),
    ("Buchclub Plus", "info@buchclub-plus.example"),
    ("Sportshop 24", "newsletter@sportshop24.example"),
    ("Kochbox", "hallo@kochbox.example"),
    ("Gadget Corner", "promo@gadget-corner.example"),
    ("Wein & Mehr", "news@wein-und-mehr.example"),
    ("Pet Supplies", "deals@petsupplies.example"),
    ("Möbel Markt", "aktionen@moebel-markt.example"),
    ("Streaming Weekly", "digest@streaming-weekly.example"),
    ("Kino Aktuell", "newsletter@kino-aktuell.example"),
    ("Drogerie Direkt", "angebote@drogerie-direkt.example"),
    ("Outdoor Gear", "news@outdoor-gear.example"),
    ("City Events", "events@city-events.example"),
    ("Bargain Zone", "deals@bargain-zone.example"),
    ("Daily Brief", "brief@daily-brief.example"),
    ("Spielwaren Shop", "info@spielwaren-shop.example"),
    ("Photo Prints", "offers@photo-prints.example"),
    ("Beauty Box", "hello@beauty-box.example"),
    ("Auto Teile", "newsletter@auto-teile.example"),
    ("Hotel Finder", "deals@hotel-finder.example"),
    ("Music Store", "news@music-store.example"),
    ("Fitness Club", "team@fitness-club.example"),
    ("Kaffee Rösterei", "post@kaffee-roesterei.example"),
    ("Crypto Digest", "digest@crypto-digest.example"),
)

_SOCIAL_SENDERS: tuple[tuple[str, str], ...] = (
    ("SocialNet", "notifications@socialnet.example"),
    ("PhotoShare", "noreply@photoshare.example"),
    ("ProNetwork", "updates@pro-network.example"),
    ("ForumHub", "notify@forumhub.example"),
)

_OTP_SENDERS: tuple[tuple[str, str], ...] = (
    ("CloudBox", "no-reply@cloudbox.example"),
    ("GameHub", "verify@gamehub.example"),
    ("Streamly", "security@streamly.example"),
    ("DevPortal", "login@devportal.example"),
    ("ChatApp", "account@chatapp.example"),
    ("Ride App", "auth@rideapp.example"),
    ("Food Order", "codes@foodorder.example"),
)

_INVOICE_SENDERS: tuple[tuple[str, str], ...] = (
    ("Buchladen", "rechnung@buchladen.example"),
    ("HostingCo", "billing@hostingco.example"),
    ("Telco Mobile", "invoice@telco-mobile.example"),
    ("Energie Versorger", "rechnung@energie-versorger.example"),
    ("Shopmarkt", "noreply@shopmarkt.example"),
    ("Ride App", "receipts@rideapp.example"),
    ("SoftwareCo", "billing@softwareco.example"),
    ("Versandhaus", "service@versandhaus.example"),
)

_AMBIGUOUS_SENDERS: tuple[tuple[str, str], ...] = (
    ("Mega Shop", "noreply@mega-shop.example"),
    ("Modehaus", "info@modehaus.example"),
    ("Electro World", "service@electro-world.example"),
    ("Furniture Direct", "hello@furniture-direct.example"),
    ("Schuh Paradies", "kundenservice@schuh-paradies.example"),
)

_HUMAN_CONTACTS: tuple[tuple[str, str], ...] = (
    ("Mama", "mama.k@freemail.example"),
    ("Papa", "papa.k@webpost.example"),
    ("Lena Schmidt", "lena.schmidt@freemail.example"),
    ("Tom Becker", "tom.becker@mailbox-de.example"),
    ("Oma Gerda", "oma.gerda@webpost.example"),
    ("Jonas", "jonas88@freemail.example"),
    ("Mia Wagner", "mia.wagner@mailbox-de.example"),
    ("Ben Fischer", "ben.fischer@freemail.example"),
)

_HUMAN_STRANGERS: tuple[tuple[str, str], ...] = (
    ("Kai Vogel", "kai.vogel@freemail.example"),
    ("Sara Lange", "sara.lange@webpost.example"),
    ("Emil Roth", "emil.roth@mailbox-de.example"),
    ("Nina Hoff", "nina.hoff@freemail.example"),
)

# (display name, address, kind)
_CRITICAL_SENDERS: tuple[tuple[str, str, str], ...] = (
    ("RA Dr. Müller", "mueller@kanzlei-mueller-partner.example", "lawyer"),
    ("Notariat Berg", "info@notariat-berg.example", "notary"),
    ("Finanzamt Nord", "poststelle@finanzamt-nord.example", "tax_office"),
    ("Bürgeramt", "service@buergeramt-stadt.example", "authority"),
    ("Hausverwaltung Krause", "verwaltung@hausverwaltung-krause.example", "landlord"),
    ("Praxis Dr. Weber", "termine@praxis-dr-weber.example", "doctor"),
    ("Krankenkasse Plus", "service@krankenkasse-plus.example", "insurer"),
    ("Sparbank Direkt", "kundenservice@sparbank-direkt.example", "bank"),
)

_PROMO_SUBJECTS = (
    "Nur heute: {pct} % Rabatt auf Ihre Lieblingsprodukte",
    "Unsere Neuheiten für den {season}",
    "Weekly digest #{n}: top stories",
    "Flash sale ends at midnight",
    "Ihr persönlicher Gutschein über {amt} EUR",
    "Last chance: free shipping on all orders",
    "Newsletter {month}/{year}",
    "{pct}% off everything this weekend",
    "Exklusiv für Abonnenten: Vorverkauf startet",
    "This week's picks just for you",
)

_SOCIAL_SUBJECTS = (
    "{name} mentioned you in a comment",
    "You have {n} new notifications",
    "{name} sent you a message",
    "{name} hat dein Foto kommentiert",
    "See who viewed your profile this week",
)

_OTP_SUBJECTS = (
    "Your verification code: {code}",
    "{code} is your login code",
    "Ihr Bestätigungscode lautet {code}",
    "Sign-in attempt: use code {code}",
    "Dein Anmeldecode: {code}",
    "Security code for your account",
)

_AMBIGUOUS_TRANSACTIONAL = (
    "Ihr Paket ist unterwegs",
    "Your order has shipped",
    "Update zu Ihrem Auftrag {n}",
    "Your return has been processed",
    "Ihr Kundenkonto wurde aktualisiert",
    "Delivery scheduled for tomorrow",
)

_AMBIGUOUS_PROMOTIONAL = (
    "Wir haben etwas für Sie ausgesucht",
    "Picked for you: new arrivals",
    "Ihre Wunschliste: Preise gesenkt",
    "Members-only preview",
    "Das könnte Ihnen auch gefallen",
)

_FIRST_NAMES = ("Alex", "Chris", "Jamie", "Robin", "Kim", "Luca", "Noah", "Paula")


@dataclass(frozen=True, slots=True)
class GeneratedMessage:
    folder: str
    raw: bytes
    message_id: str
    date: datetime
    truth: Category | None  # None for the owner's own Sent messages
    detail: str
    flags: frozenset[str] = frozenset()


@dataclass
class GeneratedMailbox:
    seed: int
    count: int
    now: datetime
    messages: list[GeneratedMessage] = field(default_factory=list)

    def inbox(self) -> list[GeneratedMessage]:
        return [m for m in self.messages if m.folder == INBOX]

    def to_mock_mailbox(self, root: Path | None = None) -> MockMailbox:
        box = MockMailbox(root)
        for name, special_use in FOLDERS:
            box.add_folder(name, special_use)
        # Append in date order so that UIDs grow with time, as on a real server.
        for msg in sorted(self.messages, key=lambda m: (m.date, m.message_id)):
            box.append(msg.folder, msg.raw, msg.flags)
        return box


def category_counts(count: int) -> dict[Category, int]:
    """Scale the blueprint distribution to count messages (largest remainder method)."""
    if count < 0:
        msg = "count must not be negative"
        raise ValueError(msg)
    total = sum(n for _, n in DISTRIBUTION)
    exact = [(cat, n * count / total) for cat, n in DISTRIBUTION]
    result = {cat: int(value) for cat, value in exact}
    remaining = count - sum(result.values())
    by_remainder = sorted(exact, key=lambda item: item[1] - int(item[1]), reverse=True)
    for cat, _ in by_remainder[:remaining]:
        result[cat] += 1
    return result


def _pdf_bytes(label: str) -> bytes:
    return (
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
        b"% " + label.encode("ascii") + b"\n"
        b"trailer<</Root 1 0 R>>\n%%EOF\n"
    )


class _Generator:
    def __init__(self, seed: int, now: datetime) -> None:
        self.rng = random.Random(seed)
        self.now = now
        self.seq = 0
        self.messages: list[GeneratedMessage] = []
        # contact address -> list of (message_id, subject, date) of owner's sent mails
        self.sent_to: dict[str, list[tuple[str, str, datetime]]] = {}

    # -- primitives -------------------------------------------------------------

    def msgid(self, domain: str) -> str:
        self.seq += 1
        return f"<{self.rng.getrandbits(48):012x}.{self.seq:05d}@{domain}>"

    def age(self, min_age: timedelta, max_age: timedelta) -> datetime:
        span = (max_age - min_age).total_seconds()
        return self.now - min_age - timedelta(seconds=int(self.rng.random() * span))

    def pick[T](self, options: tuple[T, ...]) -> T:
        return options[self.rng.randrange(len(options))]

    def build(
        self,
        *,
        folder: str,
        truth: Category | None,
        detail: str,
        sender: tuple[str, str],
        to: tuple[str, str],
        subject: str,
        date: datetime,
        body: str,
        headers: tuple[tuple[str, str], ...] = (),
        html: bool = False,
        attachment: tuple[str, str, bytes] | None = None,
        in_reply_to: str | None = None,
        references: tuple[str, ...] = (),
        flags: frozenset[str] = frozenset(),
    ) -> GeneratedMessage:
        domain = sender[1].rsplit("@", 1)[1]
        message_id = self.msgid(domain)
        msg = EmailMessage(policy=policy.SMTP)
        msg["From"] = formataddr(sender)
        msg["To"] = formataddr(to)
        msg["Subject"] = subject
        msg["Date"] = format_datetime(date)
        msg["Message-ID"] = message_id
        msg["MIME-Version"] = "1.0"
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if references:
            msg["References"] = " ".join(references)
        for name, value in headers:
            msg[name] = value
        msg.set_content(body)
        if html:
            paragraphs = "".join(f"<p>{line}</p>" for line in body.splitlines() if line)
            msg.add_alternative(f"<html><body>{paragraphs}</body></html>", subtype="html")
        if attachment is not None:
            filename, ctype, data = attachment
            maintype, subtype = ctype.split("/", 1)
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
        for part in msg.walk():
            if part.is_multipart():
                part.set_boundary(f"=_ms_{self.rng.getrandbits(64):016x}")
        if truth is not None:
            msg[TRUTH_HEADER] = truth.value
            msg[TRUTH_DETAIL_HEADER] = detail
        generated = GeneratedMessage(
            folder=folder,
            raw=msg.as_bytes(policy=policy.SMTP),
            message_id=message_id,
            date=date,
            truth=truth,
            detail=detail,
            flags=flags,
        )
        self.messages.append(generated)
        return generated

    def inbox_flags(self) -> frozenset[str]:
        return frozenset({"\\Seen"}) if self.rng.random() < 0.6 else frozenset()

    @staticmethod
    def variants(n: int, edges: tuple[str, ...], fill: Callable[[int], str]) -> list[str]:
        """Edge-case variants first (as many as fit), the rest from fill(index)."""
        return [edges[i] if i < len(edges) else fill(i) for i in range(n)]

    # -- owner's sent mail ----------------------------------------------------------

    def sent_mail(self, contact: tuple[str, str], subject: str, date: datetime) -> str:
        generated = self.build(
            folder=SENT,
            truth=None,
            detail="owner_sent",
            sender=(OWNER_NAME, OWNER_ADDR),
            to=contact,
            subject=subject,
            date=date,
            body=f"Hallo {contact[0]},\n\nkurze Nachricht von mir.\n\nViele Grüße\nSam",
            flags=frozenset({"\\Seen"}),
        )
        self.sent_to.setdefault(contact[1], []).append((generated.message_id, subject, date))
        return generated.message_id

    def seed_sent_folder(self) -> None:
        topics = (
            "Wochenende",
            "Geburtstag",
            "Fotos vom Urlaub",
            "Termin nächste Woche",
            "Rezept",
            "Umzug",
        )
        for contact in _HUMAN_CONTACTS:
            for _ in range(2 + self.rng.randrange(3)):
                date = self.age(timedelta(days=30), timedelta(days=900))
                self.sent_mail(contact, self.pick(topics), date)
        for name, addr, kind in _CRITICAL_SENDERS:
            if kind in {"lawyer", "landlord", "doctor"}:
                date = self.age(timedelta(days=60), timedelta(days=700))
                self.sent_mail((name, addr), f"Anfrage ({kind})", date)

    # -- inbox categories -----------------------------------------------------------

    def promo(self, n: int) -> None:
        weights = [1.0 / (rank**1.1) for rank in range(1, len(_NEWSLETTER_SENDERS) + 1)]
        social_share = 120 / 1120

        def fill(_: int) -> str:
            if self.rng.random() < social_share:
                return "social"
            return self.pick(("full", "full", "unsub_only", "precedence_only", "listid_only"))

        edges = ("spoofed_display_name", "spoofed_display_name", "html_only_newsletter")
        for variant in self.variants(n, edges, fill):
            date = self.age(timedelta(hours=2), timedelta(days=1000))
            if variant == "social":
                sender = self.pick(_SOCIAL_SENDERS)
                subject = self.pick(_SOCIAL_SUBJECTS).format(
                    name=self.pick(_FIRST_NAMES), n=1 + self.rng.randrange(9)
                )
                body = f"{subject}.\nOpen the app to see more.\nManage notification settings."
            else:
                sender = self.rng.choices(_NEWSLETTER_SENDERS, weights=weights, k=1)[0]
                subject = self.pick(_PROMO_SUBJECTS).format(
                    pct=self.pick((10, 15, 20, 30, 50)),
                    amt=self.pick((5, 10, 20)),
                    n=1 + self.rng.randrange(300),
                    season=self.pick(("Sommer", "Winter", "Herbst", "Frühling")),
                    month=1 + self.rng.randrange(12),
                    year=self.pick((2024, 2025, 2026)),
                )
                body = (
                    f"{subject}\n\nEntdecken Sie unsere aktuellen Angebote.\n"
                    "Sie erhalten diese E-Mail, weil Sie unseren Newsletter abonniert haben.\n"
                    "Abmelden / Unsubscribe: siehe Link im Footer."
                )
            if variant == "spoofed_display_name":
                sender = ("Mama", "deals@bargain-zone.example")
                subject = "Schau mal, was ich für dich gefunden habe"
            domain = sender[1].rsplit("@", 1)[1]
            token = f"{self.rng.getrandbits(40):010x}"
            unsub = f"<https://{domain}/u/{token}>, <mailto:unsubscribe@{domain}?subject=unsub>"
            headers: tuple[tuple[str, str], ...]
            if variant == "unsub_only":
                headers = (("List-Unsubscribe", f"<mailto:unsubscribe@{domain}>"),)
            elif variant == "precedence_only":
                headers = (("Precedence", "bulk"), ("X-Mailer", "BulkMailer 4.2"))
            elif variant == "listid_only":
                headers = (("List-Id", f"Newsletter <news.{domain}>"),)
            else:
                headers = (
                    ("List-Unsubscribe", unsub),
                    ("List-Unsubscribe-Post", "List-Unsubscribe=One-Click"),
                    ("Precedence", "bulk"),
                    ("List-Id", f"<news.{domain}>"),
                    ("X-Campaign-Id", token),
                )
            self.build(
                folder=INBOX,
                truth=Category.PROMO_NEWSLETTER,
                detail=variant,
                sender=sender,
                to=(OWNER_NAME, OWNER_ADDR),
                subject=subject,
                date=date,
                body=body,
                headers=headers,
                html=variant == "html_only_newsletter" or self.rng.random() < 0.4,
                flags=self.inbox_flags(),
            )

    def otp_code(self) -> str:
        style = self.rng.randrange(3)
        if style == 0:
            return f"{self.rng.randrange(10**6):06d}"
        if style == 1:
            return f"{self.rng.randrange(10**8):08d}"
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        chars = "".join(self.pick(tuple(alphabet)) for _ in range(6))
        return f"{chars[:3]}-{chars[3:]}"

    def otp(self, n: int) -> None:
        edges = ("boundary_48h_plus", "boundary_48h_plus", "boundary_48h_plus")
        for variant in self.variants(n, edges, lambda _: "standard"):
            if variant == "boundary_48h_plus":
                date = self.now - timedelta(hours=48, minutes=1 + self.rng.randrange(30))
            else:
                date = self.age(timedelta(hours=49), timedelta(days=700))
            sender = self.pick(_OTP_SENDERS)
            code = self.otp_code()
            subject = self.pick(_OTP_SUBJECTS).format(code=code)
            body = (
                f"Use {code} to sign in. The code expires in 10 minutes.\n"
                f"Ihr Code: {code}. Der Code ist 10 Minuten gültig.\n"
                "If you did not request this code, you can ignore this email."
            )
            headers = (("Auto-Submitted", "auto-generated"),) if self.rng.random() < 0.5 else ()
            self.build(
                folder=INBOX,
                truth=Category.OTP_EXPIRED,
                detail=variant,
                sender=sender,
                to=(OWNER_NAME, OWNER_ADDR),
                subject=subject,
                date=date,
                body=body,
                headers=headers,
                flags=self.inbox_flags(),
            )

    def invoice(self, n: int) -> None:
        def fill(_: int) -> str:
            roll = self.rng.random()
            if roll < 0.6:
                return "pdf_attachment"
            if roll < 0.8:
                return "order_confirmation"
            return "payment_confirmation"

        edges = (
            "pdf_octet_stream",
            "pdf_octet_stream",
            "noreply_with_unsubscribe",
            "noreply_with_unsubscribe",
            "noreply_with_unsubscribe",
        )
        for variant in self.variants(n, edges, fill):
            sender = self.pick(_INVOICE_SENDERS)
            number = f"RE-{self.rng.randrange(2023, 2027)}-{self.rng.randrange(10**5):05d}"
            amount = f"{self.rng.randrange(5, 900)},{self.rng.randrange(100):02d} EUR"
            date = self.age(timedelta(days=1), timedelta(days=1000))
            attachment: tuple[str, str, bytes] | None = None
            headers: tuple[tuple[str, str], ...] = ()
            if variant in {"pdf_attachment", "noreply_with_unsubscribe"}:
                subject = self.pick(("Ihre Rechnung {nr}", "Invoice {nr} for your order"))
                attachment = (f"Rechnung_{number}.pdf", "application/pdf", _pdf_bytes(number))
            elif variant == "pdf_octet_stream":
                subject = "Your invoice {nr}"
                attachment = (
                    f"INVOICE_{number}.PDF",
                    "application/octet-stream",
                    _pdf_bytes(number),
                )
            elif variant == "order_confirmation":
                subject = self.pick(("Bestellbestätigung {nr}", "Order confirmation #{nr}"))
            else:
                subject = self.pick(("Zahlungsbestätigung {nr}", "Payment received - receipt {nr}"))
            if variant == "noreply_with_unsubscribe":
                sender = ("Shopmarkt", "noreply@shopmarkt.example")
                headers = (("List-Unsubscribe", "<mailto:unsubscribe@shopmarkt.example>"),)
            body = (
                f"Vielen Dank für Ihren Einkauf.\nBeleg-Nr.: {number}\n"
                f"Gesamtbetrag: {amount}\nThank you for your purchase. Total: {amount}"
            )
            self.build(
                folder=INBOX,
                truth=Category.INVOICE_RECEIPT,
                detail=variant,
                sender=sender,
                to=(OWNER_NAME, OWNER_ADDR),
                subject=subject.format(nr=number),
                date=date,
                body=body,
                headers=headers,
                attachment=attachment,
                flags=self.inbox_flags(),
            )

    def ambiguous(self, n: int) -> None:
        def fill(_: int) -> str:
            return "transactional" if self.rng.random() < 0.5 else "promotional"

        for variant in self.variants(n, (), fill):
            sender = self.pick(_AMBIGUOUS_SENDERS)
            date = self.age(timedelta(hours=6), timedelta(days=900))
            if variant == "transactional":
                subject = self.pick(_AMBIGUOUS_TRANSACTIONAL).format(
                    n=self.rng.randrange(10**6, 10**7)
                )
                body = f"{subject}.\nDetails finden Sie in Ihrem Kundenkonto."
            else:
                subject = self.pick(_AMBIGUOUS_PROMOTIONAL)
                body = f"{subject}.\nJetzt entdecken in unserem Shop."
            self.build(
                folder=INBOX,
                truth=Category.AMBIGUOUS_SHOP,
                detail=variant,
                sender=sender,
                to=(OWNER_NAME, OWNER_ADDR),
                subject=subject,
                date=date,
                body=body,
                html=self.rng.random() < 0.5,
                flags=self.inbox_flags(),
            )

    def human(self, n: int) -> None:
        def fill(_: int) -> str:
            roll = self.rng.random()
            if roll < 0.45:
                return "reply_in_thread"
            if roll < 0.8:
                return "known_contact"
            return "unknown_freemail"

        edges = (
            "mentions_code",
            "forwarded_promo",
            "reply_in_thread",
            "unknown_freemail",
        )
        for variant in self.variants(n, edges, fill):
            in_reply_to: str | None = None
            references: tuple[str, ...] = ()
            if variant == "unknown_freemail":
                sender = self.pick(_HUMAN_STRANGERS)
                subject = self.pick(
                    ("Hallo aus dem Sportverein", "Frage zur Wohnung", "Kennst du mich noch?")
                )
                body = f"Hallo Sam,\n\nhier ist {sender[0]}. Hast du kurz Zeit?\n\nLG"
                date = self.age(timedelta(hours=3), timedelta(days=600))
            else:
                sender = self.pick(_HUMAN_CONTACTS)
                date = self.age(timedelta(hours=3), timedelta(days=600))
                subject = self.pick(("Na, wie geht's?", "Foto", "Sonntag Essen?", "Kurze Frage"))
                body = f"Hi Sam,\n\nwollte mich mal melden.\n\nLiebe Grüße\n{sender[0]}"
                if variant == "reply_in_thread":
                    sent_id, sent_subject, sent_date = self.pick(tuple(self.sent_to[sender[1]]))
                    in_reply_to = sent_id
                    references = (sent_id,)
                    subject = f"Re: {sent_subject}"
                    date = sent_date + timedelta(hours=1 + self.rng.randrange(72))
                elif variant == "mentions_code":
                    subject = "WLAN"
                    body = "Hi Sam,\n\nder WLAN-Code ist 4711-0815, gilt bis Sonntag.\n\nMama"
                elif variant == "forwarded_promo":
                    subject = "Fwd: 20 % Rabatt bei Store Alpha"
                    body = (
                        "Schau mal, das wäre doch was für dich!\n\n"
                        "---------- Forwarded ----------\nNur heute 20 % Rabatt."
                    )
            self.build(
                folder=INBOX,
                truth=Category.PROTECTED_HUMAN,
                detail=variant,
                sender=sender,
                to=(OWNER_NAME, OWNER_ADDR),
                subject=subject,
                date=date,
                body=body,
                in_reply_to=in_reply_to,
                references=references,
                flags=self.inbox_flags(),
            )

    def critical(self, n: int) -> None:
        subjects = {
            "lawyer": ("Ihr Mandat: Aktenzeichen {az}", "Schriftsatz der Gegenseite ({az})"),
            "notary": ("Entwurf Kaufvertrag", "Beurkundungstermin"),
            "tax_office": ("Ihr Steuerbescheid {year}", "Rückfrage zur Einkommensteuer {year}"),
            "authority": ("Terminbestätigung Bürgeramt", "Ihr Antrag {az}"),
            "landlord": ("Nebenkostenabrechnung {year}", "Mietvertrag - Nachtrag"),
            "doctor": ("Terminbestätigung", "Ihre Laborergebnisse"),
            "insurer": ("Ihre Leistungsabrechnung", "Änderung Ihres Versicherungsschutzes"),
            "bank": ("Wichtige Information zu Ihrem Konto", "Kontoauszug verfügbar"),
        }
        edges = ("newsletter_from_protected", "otp_from_bank", "reply_in_thread", "letter_with_pdf")

        def fill(_: int) -> str:
            roll = self.rng.random()
            if roll < 0.2:
                return "reply_in_thread"
            if roll < 0.45:
                return "letter_with_pdf"
            return "letter"

        for variant in self.variants(n, edges, fill):
            name, addr, kind = self.pick(_CRITICAL_SENDERS)
            date = self.age(timedelta(days=1), timedelta(days=900))
            az = f"{self.rng.randrange(10, 99)}/{self.rng.randrange(1000, 9999)}"
            year = self.pick((2024, 2025))
            headers: tuple[tuple[str, str], ...] = ()
            attachment: tuple[str, str, bytes] | None = None
            in_reply_to: str | None = None
            references: tuple[str, ...] = ()
            subject = self.pick(subjects[kind]).format(az=az, year=year)
            body = (
                "Sehr geehrte Damen und Herren,\n\n"
                f"anbei unsere Nachricht zu {subject}.\n\nMit freundlichen Grüßen\n{name}"
            )
            if variant == "newsletter_from_protected":
                name, addr = (
                    "Kanzlei Müller & Partner",
                    "newsletter@kanzlei-mueller-partner.example",
                )
                subject = "Mandanten-Newsletter: Neues im Mietrecht"
                headers = (
                    ("List-Unsubscribe", "<mailto:unsubscribe@kanzlei-mueller-partner.example>"),
                    ("Precedence", "bulk"),
                )
            elif variant == "otp_from_bank":
                name, addr = "Sparbank Direkt", "tan@sparbank-direkt.example"
                code = f"{self.rng.randrange(10**6):06d}"
                subject = f"Ihre TAN: {code}"
                body = f"Ihre TAN lautet {code}. Sie ist 5 Minuten gültig."
                date = self.age(timedelta(days=3), timedelta(days=400))
            elif variant == "reply_in_thread":
                threads = [
                    (a, items)
                    for a, items in self.sent_to.items()
                    if a.endswith(".example") and a.split("@")[1] not in FREEMAIL_DOMAINS
                ]
                addr, items = self.pick(tuple(threads))
                name = next(s[0] for s in _CRITICAL_SENDERS if s[1] == addr)
                sent_id, sent_subject, sent_date = self.pick(tuple(items))
                in_reply_to, references = sent_id, (sent_id,)
                subject = f"Re: {sent_subject}"
                date = sent_date + timedelta(days=1 + self.rng.randrange(10))
            elif variant == "letter_with_pdf":
                attachment = (
                    f"Schreiben_{az.replace('/', '-')}.pdf",
                    "application/pdf",
                    _pdf_bytes(az),
                )
            self.build(
                folder=INBOX,
                truth=Category.PROTECTED_CRITICAL,
                detail=variant,
                sender=(name, addr),
                to=(OWNER_NAME, OWNER_ADDR),
                subject=subject,
                date=date,
                body=body,
                headers=headers,
                attachment=attachment,
                in_reply_to=in_reply_to,
                references=references,
                flags=self.inbox_flags(),
            )


def generate_mailbox(
    seed: int = DEFAULT_SEED, count: int = DEFAULT_COUNT, now: datetime = REFERENCE_NOW
) -> GeneratedMailbox:
    """Generate the synthetic mailbox. Same arguments always give identical bytes."""
    if now.tzinfo is None:
        msg = "now must be timezone-aware"
        raise ValueError(msg)
    counts = category_counts(count)
    gen = _Generator(seed, now)
    gen.seed_sent_folder()
    gen.promo(counts[Category.PROMO_NEWSLETTER])
    gen.otp(counts[Category.OTP_EXPIRED])
    gen.ambiguous(counts[Category.AMBIGUOUS_SHOP])
    gen.invoice(counts[Category.INVOICE_RECEIPT])
    gen.human(counts[Category.PROTECTED_HUMAN])
    gen.critical(counts[Category.PROTECTED_CRITICAL])
    return GeneratedMailbox(seed=seed, count=count, now=now, messages=gen.messages)


def read_truth(raw: bytes) -> tuple[str | None, str | None]:
    """Read (truth, detail) from a generated message. Only for tests and benchmarks."""
    from email.parser import BytesHeaderParser  # noqa: PLC0415

    headers = BytesHeaderParser(policy=policy.default).parsebytes(raw)
    truth = headers.get(TRUTH_HEADER)
    detail = headers.get(TRUTH_DETAIL_HEADER)
    return (str(truth) if truth else None, str(detail) if detail else None)
