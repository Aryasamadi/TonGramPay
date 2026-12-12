"""Configuration loaded exclusively from environment variables. No secret has a default."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Mapping

from .security.crypto import CryptoError, _load_key

# Inside the container the webhook server must accept connections from Caddy and the Docker port mapping.
# It is not exposed on the host: docker-compose publishes it only on 127.0.0.1, and Caddy forwards only
# /telegram/webhook. Outside Docker, set LISTEN_HOST=127.0.0.1.
DEFAULT_LISTEN_HOST = "0.0.0.0"  # nosec B104 - container-internal bind, see comment above
_TOKEN_RE = re.compile(r"^(\d{5,12}):[A-Za-z0-9_-]{30,}$")
_SECRET_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,256}$")


class ConfigError(Exception):
    pass


def _bool(v: str | None, default: bool) -> bool:
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _int(env: Mapping[str, str], key: str, default: int, lo: int, hi: int, errors: list[str]) -> int:
    raw = env.get(key)
    if raw in (None, ""):
        return default
    try:
        v = int(str(raw).strip())
    except ValueError:
        errors.append(f"{key} must be an integer")
        return default
    if not lo <= v <= hi:
        errors.append(f"{key} must be between {lo} and {hi}")
    return v


@dataclass(frozen=True)
class Settings:
    bot_token: str
    bot_id: int
    database_url: str
    master_key: str
    master_key_id: str
    admin_ids: frozenset[int]
    bot_username: str | None = None
    mode: str = "webhook"  # webhook | polling
    webhook_public_url: str | None = None
    webhook_path: str = "/telegram/webhook"
    webhook_secret: str | None = None
    listen_host: str = DEFAULT_LISTEN_HOST
    listen_port: int = 8080
    health_port: int = 8081
    network_id: str = "-239"  # Telegram Money supports TON mainnet only
    intent_ttl_seconds: int = 1800
    tx_valid_seconds: int = 300
    expiry_grace_seconds: int = 180
    challenge_ttl_seconds: int = 300
    sign_max_age_seconds: int = 900
    # Widget-free wallet verification: how long the user has to send the unique micro-payment.
    micropay_ttl_seconds: int = 1800
    # Challenge amount = base + unique part (< 0.01 TON). Base must be >= the wallet's minimum send amount.
    micropay_base_nano: int = 100_000_000  # 0.1 TON (Telegram "Money"/Gram minimum)
    micropay_step_nano: int = 1_000  # 6 decimals; use 10000/100000/1000000 if a wallet accepts fewer decimals
    min_amount_nano: int = 10_000_000  # 0.01 TON
    max_amount_nano: int = 10_000 * 10 ** 9
    max_open_intents_per_user: int = 5
    require_verified_recipient: bool = True
    allow_comment_only_confirmation: bool = False
    confirmation_quorum: int = 1
    # Unresolved widget verification is handed to an admin after this long (nothing is credited).
    report_review_after_seconds: int = 10800
    # A transfer seen while the order's widget report is pending waits at most this long for it.
    deferred_wait_seconds: int = 14400
    # Provider data that stays incomplete this long goes to manual review with the evidence recorded.
    incomplete_data_review_seconds: int = 3600
    # Finality: masterchain blocks the indexer must have committed after the transaction's block.
    finality_mc_margin: int = 1
    # Calibrated numeric Toncenter `finality` value meaning "finalized" (None = not enforced).
    toncenter_finalized_value: int | None = None
    # The scanner treats an account as fully read only up to (indexer head time - this margin).
    indexer_lag_margin_seconds: int = 10
    explorer_tx_url: str = "https://tonviewer.com/transaction/{hash}"
    explorer_address_url: str = "https://tonviewer.com/{address}"
    worker_poll_seconds: float = 3.0
    scan_interval_seconds: float = 15.0
    log_level: str = "INFO"
    log_json: bool = True
    backup_dir: str = "/backups"
    backup_passphrase: str | None = None
    send_backup_to_admin: bool = False
    toncenter_bootstrap_key: str | None = None
    toncenter_base_url: str = "https://toncenter.com"
    tonapi_bootstrap_key: str | None = None
    tonapi_base_url: str = "https://tonapi.io"
    old_master_keys: dict[str, str] = field(default_factory=dict)

    @property
    def sign_domain(self) -> str:
        return f"bot{self.bot_id}"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        errors: list[str] = []
        token = (env.get("BOT_TOKEN") or "").strip()
        m = _TOKEN_RE.match(token)
        if not m:
            errors.append("BOT_TOKEN is missing or malformed")
        bot_id = int(m.group(1)) if m else 0
        db = (env.get("DATABASE_URL") or "").strip()
        if not db.startswith(("postgres://", "postgresql://")):
            errors.append("DATABASE_URL must be a postgresql:// URL")
        mk = (env.get("MASTER_KEY") or "").strip()
        try:
            _load_key(mk)
        except CryptoError as exc:
            errors.append(str(exc))
        admins: set[int] = set()
        for part in (env.get("ADMIN_IDS") or "").replace(" ", "").split(","):
            if not part:
                continue
            if not part.isdigit():
                errors.append("ADMIN_IDS must be comma-separated numeric Telegram IDs")
                break
            admins.add(int(part))
        if not admins:
            errors.append("ADMIN_IDS must contain at least one Telegram ID")
        mode = (env.get("BOT_MODE") or "webhook").strip().lower()
        if mode not in ("webhook", "polling"):
            errors.append("BOT_MODE must be webhook or polling")
        wh_url = (env.get("WEBHOOK_PUBLIC_URL") or "").strip() or None
        wh_secret = (env.get("WEBHOOK_SECRET") or "").strip() or None
        if mode == "webhook":
            if not wh_url or not wh_url.startswith("https://"):
                errors.append("WEBHOOK_PUBLIC_URL must be an https:// URL in webhook mode")
            if not wh_secret or not _SECRET_TOKEN_RE.match(wh_secret):
                errors.append("WEBHOOK_SECRET must be 16-256 chars of A-Z a-z 0-9 _ -")
        network = (env.get("TON_NETWORK_ID") or "-239").strip()
        if network != "-239":
            errors.append("TON_NETWORK_ID must be -239: Telegram Money only supports mainnet")
        quorum = _int(env, "CONFIRMATION_QUORUM", 1, 1, 2, errors)
        old_keys: dict[str, str] = {}
        for item in (env.get("MASTER_KEYS_OLD") or "").split(","):
            if item.strip():
                kid, _, val = item.strip().partition("=")
                old_keys[kid] = val
        if _bool(env.get("ENABLE_USDT"), False):
            errors.append("ENABLE_USDT is not supported in this release (see docs/USDT_ROADMAP.md)")
        min_nano = _int(env, "MIN_AMOUNT_NANO", 10_000_000, 1, 10 ** 18, errors)
        max_nano = _int(env, "MAX_AMOUNT_NANO", 10_000 * 10 ** 9, 1, 10 ** 18, errors)
        if min_nano > max_nano:
            errors.append("MIN_AMOUNT_NANO must not exceed MAX_AMOUNT_NANO")
        review_after = _int(env, "REPORT_REVIEW_AFTER_SECONDS", 10800, 1800, 86400, errors)
        deferred_wait = _int(env, "DEFERRED_MATCH_WAIT_SECONDS", 14400, 1800, 172800, errors)
        incomplete_review = _int(env, "INCOMPLETE_DATA_REVIEW_SECONDS", 3600, 600, 86400, errors)
        fin_margin = _int(env, "FINALITY_MC_MARGIN", 1, 1, 20, errors)
        fin_raw = (env.get("TONCENTER_FINALIZED_VALUE") or "").strip()
        fin_value: int | None = None
        if fin_raw:
            if fin_raw.lstrip("-").isdigit():
                fin_value = int(fin_raw)
            else:
                errors.append("TONCENTER_FINALIZED_VALUE must be an integer or empty")
        lag_margin = _int(env, "INDEXER_LAG_MARGIN_SECONDS", 10, 0, 600, errors)
        mp_base = _int(env, "MICROPAY_BASE_NANO", 100_000_000, 1_000_000, 10 * 10 ** 9, errors)
        mp_step = _int(env, "MICROPAY_STEP_NANO", 1_000, 1_000, 1_000_000, errors)
        if mp_step not in (1_000, 10_000, 100_000, 1_000_000):
            errors.append("MICROPAY_STEP_NANO must be 1000, 10000, 100000 or 1000000")
        if deferred_wait < review_after:
            errors.append("DEFERRED_MATCH_WAIT_SECONDS must be >= REPORT_REVIEW_AFTER_SECONDS")
        if errors:
            raise ConfigError("; ".join(errors))
        return cls(
            bot_token=token,
            bot_id=bot_id,
            database_url=db,
            master_key=mk,
            master_key_id=(env.get("MASTER_KEY_ID") or "k1").strip(),
            admin_ids=frozenset(admins),
            bot_username=(env.get("BOT_USERNAME") or "").lstrip("@").strip() or None,
            mode=mode,
            webhook_public_url=wh_url,
            webhook_path=(env.get("WEBHOOK_PATH") or "/telegram/webhook").strip(),
            webhook_secret=wh_secret,
            listen_host=(env.get("LISTEN_HOST") or DEFAULT_LISTEN_HOST).strip(),
            listen_port=_int(env, "LISTEN_PORT", 8080, 1, 65535, errors),
            health_port=_int(env, "HEALTH_PORT", 8081, 1, 65535, errors),
            network_id=network,
            intent_ttl_seconds=_int(env, "PAYMENT_INTENT_TTL_SECONDS", 1800, 300, 86400, errors),
            tx_valid_seconds=_int(env, "TX_VALID_SECONDS", 300, 60, 900, errors),
            expiry_grace_seconds=_int(env, "EXPIRY_GRACE_SECONDS", 180, 30, 3600, errors),
            challenge_ttl_seconds=_int(env, "SIGN_CHALLENGE_TTL_SECONDS", 300, 60, 1800, errors),
            micropay_ttl_seconds=_int(env, "MICROPAY_TTL_SECONDS", 1800, 300, 86400, errors),
            micropay_base_nano=mp_base,
            micropay_step_nano=mp_step,
            sign_max_age_seconds=_int(env, "SIGN_MAX_AGE_SECONDS", 900, 60, 3600, errors),
            min_amount_nano=min_nano,
            max_amount_nano=max_nano,
            max_open_intents_per_user=_int(env, "MAX_OPEN_INTENTS_PER_USER", 5, 1, 50, errors),
            require_verified_recipient=_bool(env.get("REQUIRE_VERIFIED_RECIPIENT"), True),
            allow_comment_only_confirmation=_bool(env.get("ALLOW_COMMENT_ONLY_CONFIRMATION"), False),
            confirmation_quorum=quorum,
            report_review_after_seconds=review_after,
            deferred_wait_seconds=deferred_wait,
            incomplete_data_review_seconds=incomplete_review,
            finality_mc_margin=fin_margin,
            toncenter_finalized_value=fin_value,
            indexer_lag_margin_seconds=lag_margin,
            explorer_tx_url=(env.get("EXPLORER_TX_URL") or "https://tonviewer.com/transaction/{hash}").strip(),
            explorer_address_url=(env.get("EXPLORER_ADDRESS_URL") or "https://tonviewer.com/{address}").strip(),
            worker_poll_seconds=float(env.get("WORKER_POLL_SECONDS") or 3.0),
            scan_interval_seconds=float(env.get("SCAN_INTERVAL_SECONDS") or 15.0),
            log_level=(env.get("LOG_LEVEL") or "INFO").upper(),
            log_json=_bool(env.get("LOG_JSON"), True),
            backup_dir=(env.get("BACKUP_DIR") or "/backups").strip(),
            backup_passphrase=(env.get("BACKUP_PASSPHRASE") or "").strip() or None,
            send_backup_to_admin=_bool(env.get("SEND_BACKUP_TO_ADMIN"), False),
            toncenter_bootstrap_key=(env.get("TONCENTER_API_KEY") or "").strip() or None,
            toncenter_base_url=(env.get("TONCENTER_BASE_URL") or "https://toncenter.com").rstrip("/"),
            tonapi_bootstrap_key=(env.get("TONAPI_API_KEY") or "").strip() or None,
            tonapi_base_url=(env.get("TONAPI_BASE_URL") or "https://tonapi.io").rstrip("/"),
            old_master_keys=old_keys,
        )

    def secrets(self) -> list[str]:
        vals = [self.bot_token, self.master_key, self.webhook_secret or "", self.backup_passphrase or "",
                self.toncenter_bootstrap_key or "", self.tonapi_bootstrap_key or ""]
        vals.extend(self.old_master_keys.values())
        dsn_pw = re.search(r"://[^:/@]+:([^@]+)@", self.database_url)
        if dsn_pw:
            vals.append(dsn_pw.group(1))
        return [v for v in vals if v]
