#!/usr/bin/env python3
# Copyright (c) 2025 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
# https://github.com/fidpa/netgear-lm1200-sms-gateway
"""
Netgear LM1200 SMS Poller (Authenticated API Version)

Polls LM1200 modem for incoming SMS messages and forwards them via Telegram.
Stores SMS locally in monthly-rotated JSON files for backup/history.

Version: 1.2.0 - Feature Release (Encryption, Retry, Health Check)

Use Case: Automatically forward 2FA/OTP codes via Telegram

Features:
 - Hash-based SMS deduplication (robust against ID resets)
 - ID reset detection (max_sms_id_seen tracking)
 - Automatic state migration (v1.0 → v1.1)
 - Authenticated API access (aiohttp + CookieJar)
 - State management (last_processed_sms_id tracking)
 - Monthly-rotated JSON storage (hash-deduplicated)
 - Telegram forwarding via Bash wrapper (exit code 2 signals new SMS)
 - Graceful shutdown on SIGTERM/SIGINT (exits at safe checkpoints)
 - Python 3.10+ type hints

Returns (check mode):
 - Exit code 0: No new SMS
 - Exit code 1: Error (authentication failed, API error, corrupt state file)
 - Exit code 2: New SMS forwarded (triggers Telegram alert in wrapper)
 - Exit code 130: SIGINT (KeyboardInterrupt)

CLI Modes:
 - check: Standard polling mode (called by timer)
 - status: Display current state (last processed ID, total count)
 - reset: Reset state (emergency use)
 - list: List all SMS in modem inbox (debug)

Repository: https://github.com/fidpa/netgear-lm1200-sms-gateway
Created: 2025-12-30
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import signal
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Any

import aiohttp

# Optional: cryptography for encryption (graceful degradation)
try:
    from cryptography.fernet import Fernet, InvalidToken
    ENCRYPTION_AVAILABLE = True
except ImportError:
    ENCRYPTION_AVAILABLE = False
    Fernet = None
    InvalidToken = None

# Configure logging (support LOG_LEVEL env var)
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}

if LOG_LEVEL not in VALID_LOG_LEVELS:
    print(f"WARNING: Invalid LOG_LEVEL='{LOG_LEVEL}', using INFO", file=sys.stderr)
    LOG_LEVEL = "INFO"

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL),
    format='%(message)s',  # Simple format, bash wrapper adds prefixes
    stream=sys.stdout
)
logger = logging.getLogger(__name__)

# Configuration (environment variables)
NETGEAR_IP = os.environ.get("NETGEAR_IP", "192.168.0.201")
NETGEAR_PASSWORD = os.environ.get("NETGEAR_ADMIN_PASSWORD", "")
API_URL = f"http://{NETGEAR_IP}/api/model.json"
LOGIN_URL = f"http://{NETGEAR_IP}/Forms/config"

# State management (configurable paths)
STATE_DIR = os.getenv("SMS_STATE_DIR", "/var/lib/netgear-sms-gateway")
STATE_FILE = Path(STATE_DIR) / "sms-poller-state.json"
SMS_STORAGE_DIR = Path(STATE_DIR)

# ============================================================================
# Configuration Constants
# ============================================================================

# HTTP Timeouts (seconds)
HTTP_TIMEOUT_SECONDS = 10  # API requests (login, SMS fetch)

# Hash List Management (deduplication)
HASH_LIST_MAX_SIZE = 1000    # Trigger cleanup when exceeded
HASH_LIST_TRIM_SIZE = 500    # Keep most recent N hashes after cleanup

# Telegram queue
PENDING_MAX_SIZE = 500       # Oldest SMS leave the queue beyond this; the archive keeps them
FORWARD_MAX_UNITS = 3500     # Telegram refuses messages over 4096; leaves room for prefix and sender

# ============================================================================
# Retry Logic Functions
# ============================================================================

def is_transient_error(error: Exception) -> bool:
    """
    Classify error as transient (retry-worthy) or permanent.

    Transient: Network timeouts, connection refused, 503/429
    Permanent: 401/404, JSON decode, authentication failures
    """
    # Network-level transient errors
    if isinstance(error, (
        aiohttp.ClientConnectorError,  # Connection refused, DNS
        aiohttp.ServerTimeoutError,    # Request timeout
        asyncio.TimeoutError,          # Generic timeout
    )):
        return True

    # HTTP status-based classification
    if isinstance(error, aiohttp.ClientResponseError):
        return error.status in [503, 429]  # Service Unavailable, Rate Limit

    # Permanent errors
    if isinstance(error, json.JSONDecodeError):
        return False  # API format changed

    if isinstance(error, Exception):
        # Authentication failures are permanent
        if "authentication failed" in str(error).lower():
            return False
        if "No security token" in str(error):
            return False

    # Default: treat unknown errors as non-transient (safe default)
    return False

async def retry_with_backoff(
    func: Callable,
    max_attempts: int = 3,
    initial_delay: float = 5.0,
    max_delay: float = 60.0,
    *args,
    **kwargs
) -> Any:
    """
    Retry async function with exponential backoff.

    Only retries transient errors. Permanent errors fail immediately.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            return await func(*args, **kwargs)

        except Exception as e:
            is_last_attempt = (attempt == max_attempts)
            is_transient = is_transient_error(e)

            if is_last_attempt or not is_transient:
                # Fail immediately if:
                # - Last attempt reached
                # - Permanent error (auth, JSON decode)
                logger.error(f"Attempt {attempt}/{max_attempts} failed: {e}")
                if not is_transient:
                    logger.error("Error classified as permanent (no retry)")
                raise

            # Exponential backoff: 5s → 10s → 20s → ...
            delay = min(initial_delay * (2 ** (attempt - 1)), max_delay)
            logger.warning(
                f"Attempt {attempt}/{max_attempts} failed (transient): {e}. "
                f"Retrying in {delay}s..."
            )
            await asyncio.sleep(delay)

            # Check for shutdown signal during retry delay
            if shutdown_requested:
                logger.info("Shutdown requested during retry, aborting")
                raise KeyboardInterrupt()

    raise Exception("Retry logic exhausted")  # Should never reach

# Global shutdown flag
shutdown_requested = False

@dataclass
class SMSMessage:
    """
    Represents a single SMS message.

    Attributes:
        id: Unique SMS ID from modem
        number: Sender phone number
        time: Timestamp string from modem
        content: SMS message text
        read: Whether SMS was marked as read
    """
    id: int
    number: str
    time: str
    content: str
    read: bool

def compute_sms_hash(sms: SMSMessage) -> str:
    """
    Berechnet eindeutigen Hash für SMS zur Deduplizierung.

    Hash basiert auf: number + time + content
    (ID wird bewusst ausgelassen, da sie resetten kann)

    Args:
        sms: SMSMessage Objekt

    Returns:
        SHA256 Hash (erste 16 Zeichen für Kompaktheit)
    """
    hash_input = f"{sms.number}|{sms.time}|{sms.content}"
    return hashlib.sha256(hash_input.encode('utf-8')).hexdigest()[:16]


def get_encryption_key() -> bytes | None:
    """Load encryption key from file or ENV. Returns None if disabled."""
    if not ENCRYPTION_AVAILABLE:
        if os.getenv("SMS_ENCRYPTION_ENABLED", "false").lower() == "true":
            logger.warning("Encryption requested but cryptography module not available (install: pip install cryptography)")
        return None

    if not os.getenv("SMS_ENCRYPTION_ENABLED", "false").lower() == "true":
        return None

    # Try key file first (primary method)
    key_file = Path(os.getenv("SMS_ENCRYPTION_KEY_FILE",
                             "/etc/netgear-sms-gateway/.encryption.key"))
    if key_file.exists():
        try:
            return key_file.read_bytes().strip()
        except OSError as e:
            logger.error(f"Failed to read encryption key file: {e}")
            raise

    # Fallback to ENV var (for systemd secrets)
    key_env = os.getenv("SMS_ENCRYPTION_KEY")
    if key_env:
        return key_env.encode('utf-8')

    raise Exception("SMS_ENCRYPTION_ENABLED=true but no key found")

def encrypt_sms_content(content: str, key: bytes | None) -> str:
    """Encrypt SMS content using Fernet. Returns plaintext if key is None."""
    if key is None:
        return content

    fernet = Fernet(key)
    encrypted = fernet.encrypt(content.encode('utf-8'))
    return f"ENC:{encrypted.decode('ascii')}"  # Prefix for detection

def decrypt_sms_content(content: str, key: bytes | None) -> str:
    """Decrypt SMS content if encrypted (ENC: prefix). Handles plaintext gracefully."""
    if key is None or not content.startswith("ENC:"):
        return content  # Plaintext or encryption disabled

    try:
        fernet = Fernet(key)
        encrypted = content[4:].encode('ascii')  # Remove ENC: prefix
        return fernet.decrypt(encrypted).decode('utf-8')
    except InvalidToken:
        logger.error("Decryption failed: Invalid key or corrupted data")
        raise


def compute_sms_hash_dict(msg: dict) -> str:
    """
    Berechnet eindeutigen Hash für SMS-Dict zur Deduplizierung im JSON-Archiv.

    Gleiche Logik wie compute_sms_hash(), aber für dict statt SMSMessage.
    Uses defensive .get() to handle legacy/corrupt entries gracefully.

    Args:
        msg: SMS als dict mit keys 'number', 'time', 'content'

    Returns:
        SHA256 Hash (erste 16 Zeichen für Kompaktheit)
    """
    # Defensive: use .get() to handle legacy/corrupt entries without KeyError
    number = msg.get('number', '')
    time_str = msg.get('time', '')
    content = msg.get('content', '')
    hash_input = f"{number}|{time_str}|{content}"
    return hashlib.sha256(hash_input.encode('utf-8')).hexdigest()[:16]

def is_new_sms(sms: SMSMessage, state: 'SMSPollerState') -> bool:
    """
    Prüft ob SMS neu ist (nicht bereits verarbeitet).

    Uses hash-based deduplication only (most robust method).
    ID-based tracking is intentionally NOT used as fallback because:
    - Modem IDs can reset (after reboot, power loss, etc.)
    - Hash-based detection is content-aware and never produces false negatives
    - ID reset is only logged for informational purposes

    Args:
        sms: SMS zu prüfen
        state: Aktueller State

    Returns:
        True wenn SMS neu ist, False wenn bereits verarbeitet
    """
    sms_hash = compute_sms_hash(sms)

    # Primary: Hash-Check (zuverlässigste Methode)
    if sms_hash in state.processed_hashes:
        logger.debug(f"SMS #{sms.id} already processed (hash match)")
        return False

    # ID-Reset Detection: Wenn aktuelle max ID < historische max ID
    if state.max_sms_id_seen > 0 and sms.id < state.max_sms_id_seen:
        logger.info(f"ID reset detected: current={sms.id}, max_seen={state.max_sms_id_seen}")

    return True

def shorten_for_forwarding(content: str) -> str:
    """Shorten a text Telegram would refuse for its length. An emoji counts as two units, as in UTF-16."""
    units = content.encode('utf-16-le')
    if len(units) <= 2 * FORWARD_MAX_UNITS:
        return content
    shortened = units[:2 * FORWARD_MAX_UNITS].decode('utf-16-le', errors='ignore')
    return f"{shortened}\n[shortened, the archive holds the full text]"

@dataclass
class SMSPollerState:
    """
    Persistent state for SMS poller.

    Attributes:
        last_processed_sms_id: ID of last processed SMS (track new messages)
        max_sms_id_seen: Highest SMS ID ever seen (detects ID reset)
        last_check: Unix timestamp of last check
        total_sms_received: Total count of SMS received
        last_sms_timestamp: Unix timestamp of last SMS received
        latest_sms: Latest SMS (dict format, shown by `status`)
        pending_sms: SMS that Telegram has not accepted yet, oldest first. The
            wrapper removes an entry, identified by its hash, once it is sent
        processed_hashes: List of content hashes for deduplication
    """
    last_processed_sms_id: int = 0
    max_sms_id_seen: int = 0
    last_check: float = 0.0
    total_sms_received: int = 0
    last_sms_timestamp: float = 0.0
    latest_sms: dict[str, str] = field(default_factory=dict)
    pending_sms: list[dict[str, str]] = field(default_factory=list)
    processed_hashes: list[str] = field(default_factory=list)

    def update_with_new_sms(self, sms: SMSMessage, encryption_key: bytes | None) -> None:
        """Update state with newly received SMS (encrypted)."""
        sms_hash = compute_sms_hash(sms)

        # Update ID tracking
        self.last_processed_sms_id = max(self.last_processed_sms_id, sms.id)
        self.max_sms_id_seen = max(self.max_sms_id_seen, sms.id)

        # Add hash to processed set (with size limit)
        if sms_hash not in self.processed_hashes:
            self.processed_hashes.append(sms_hash)
            # Prevent unbounded growth: when exceeding max, truncate to trim size
            # This provides buffer before next truncation (hysteresis pattern)
            if len(self.processed_hashes) > HASH_LIST_MAX_SIZE:
                self.processed_hashes = self.processed_hashes[-HASH_LIST_TRIM_SIZE:]

        # Update timestamps and counters
        self.last_check = time.time()
        self.total_sms_received += 1
        self.last_sms_timestamp = time.time()
        # Store latest SMS (ENCRYPTED)
        self.latest_sms = {
            "number": sms.number,
            "time": sms.time,
            "content": encrypt_sms_content(sms.content, encryption_key)
        }
        # Queue it for Telegram (ENCRYPTED)
        self.pending_sms.append({
            "hash": sms_hash,
            "number": sms.number,
            "time": sms.time,
            "content": encrypt_sms_content(shorten_for_forwarding(sms.content), encryption_key)
        })
        excess = len(self.pending_sms) - PENDING_MAX_SIZE
        if excess > 0:
            del self.pending_sms[:excess]
            logger.error(f"Telegram queue is full, dropped the {excess} oldest SMS (the archive keeps them)")

    def mark_check(self) -> None:
        """Mark check timestamp (no new SMS)."""
        self.last_check = time.time()

def signal_handler(signum, frame):
    """
    Handle SIGTERM/SIGINT gracefully.

    For oneshot mode (check), sets flag and lets current operation complete.
    Poll function checks this flag and exits early if set.
    """
    global shutdown_requested
    sig_name = signal.Signals(signum).name
    logger.warning(f"Shutdown signal received ({sig_name})")
    shutdown_requested = True

# Register signal handlers
signal.signal(signal.SIGTERM, signal_handler)
signal.signal(signal.SIGINT, signal_handler)

def http_error(response: aiohttp.ClientResponse, message: str) -> aiohttp.ClientResponseError:
    """Build an error that carries the status, so is_transient_error() can classify it."""
    return aiohttp.ClientResponseError(
        response.request_info, response.history, status=response.status, message=message
    )

async def get_api_data(session: aiohttp.ClientSession) -> dict:
    """
    Fetch data from /api/model.json endpoint.

    Args:
        session: aiohttp ClientSession

    Returns:
        dict: JSON data from API

    Raises:
        aiohttp.ClientResponseError: If the modem answers with anything but 200
        json.JSONDecodeError: If the answer is not JSON
    """
    async with session.get(API_URL, allow_redirects=True, timeout=HTTP_TIMEOUT_SECONDS) as response:
        if response.status == 200:
            # LM1200 returns JSON with text/plain content-type, parse manually
            text = await response.text()
            return json.loads(text)
        else:
            raise http_error(response, f"API request failed with HTTP {response.status}")

async def login(session: aiohttp.ClientSession) -> bool:
    """
    Login to modem and create authenticated session.

    Args:
        session: aiohttp ClientSession with CookieJar

    Returns:
        bool: True if login successful

    Raises:
        Exception: On login failure
    """
    if not NETGEAR_PASSWORD:
        raise Exception("NETGEAR_ADMIN_PASSWORD not set")

    # Get security token from API
    data = await get_api_data(session)
    token = data.get('session', {}).get('secToken', '')

    if not token:
        raise Exception("No security token found in API response")

    # Login via Forms/config (creates session cookie)
    login_data = {
        'session.password': NETGEAR_PASSWORD,
        'token': token
    }

    async with session.post(LOGIN_URL, data=login_data,
                           allow_redirects=False, timeout=HTTP_TIMEOUT_SECONDS) as response:
        # Accept 200, 204 (No Content - success), or 302 (redirect). A wrong password
        # was measured as 400. fetch_sms_list() checks that the session is logged in.
        if response.status not in [200, 204, 302]:
            response_text = await response.text()
            raise http_error(response, f"Login failed with HTTP {response.status}: {response_text[:200]}")

        return True

def clean_text(value: Any) -> str:
    """
    Make a text field of the modem safe to hash, store and send.

    JSON can carry half of a surrogate pair (an emoji cut in two), which has no
    UTF-8 form: one such SMS would abort every run until it is deleted from the
    modem. Valid text stays as it is, and a value that is not a string is written
    the way compute_sms_hash() has always hashed it, so no hash changes.

    Args:
        value: Field as the modem sent it

    Returns:
        The text, with U+FFFD for every lone surrogate
    """
    return str(value).encode('utf-16-le', 'surrogatepass').decode('utf-16-le', 'replace')

async def fetch_sms_list(session: aiohttp.ClientSession) -> list[SMSMessage]:
    """
    Fetch SMS list from authenticated API.

    Args:
        session: Authenticated aiohttp ClientSession

    Returns:
        list[SMSMessage]: List of SMS messages from modem

    Raises:
        Exception: If the response holds no message list. The modem answers a
            session that is not logged in with HTTP 200 and leaves the list out;
            that must not pass for an empty inbox.

    Notes:
        SMS data is in ['sms']['msgs'] from /api/model.json
        Format: [{"id": "1", "sender": "+49...", "rxTime": "...", "text": "...", "read": false}, ..., {}]
        The list ends with an empty object, an empty inbox is [{}].
    """
    # Get authenticated API data
    data = await get_api_data(session)

    # Extract SMS list
    sms_data = data.get('sms', {}).get('msgs')
    if sms_data is None:
        role = data.get('session', {}).get('userRole', 'unknown')
        raise Exception(f"No SMS list in API response, login not effective (userRole: {role})")

    # Parse SMS messages
    sms_list = []
    for msg in sms_data:
        if not msg:
            continue  # The empty object that ends the list
        try:
            sms = SMSMessage(
                id=int(msg.get('id', 0)),
                number=clean_text(msg.get('sender', '')),     # API uses 'sender', not 'number'
                time=clean_text(msg.get('rxTime', '')),       # API uses 'rxTime', not 'time'
                content=clean_text(msg.get('text') or ''),    # API uses 'text', not 'content'
                read=bool(msg.get('read', False))
            )
            sms_list.append(sms)
        except (ValueError, TypeError) as e:
            logger.warning(f"Failed to parse SMS message: {e}")
            continue

    logger.info(f"Found {len(sms_list)} SMS in modem inbox")
    return sms_list

def save_sms_to_json(sms_list: list[SMSMessage], encryption_key: bytes | None) -> bool:
    """
    Save SMS to monthly-rotated JSON file (encrypted).

    Args:
        sms_list: List of SMS messages to save
        encryption_key: Fernet key for encryption (None = plaintext)

    Returns:
        bool: True if save successful

    Notes:
        Format: /var/lib/netgear-sms-gateway/sms-inbox-YYYY-MM.json
        Appends to existing file (keeps history)
        SMS content is encrypted if key provided (ENC: prefix)
    """
    if not sms_list:
        return True

    try:
        # Get current month for filename
        current_month = datetime.now().strftime('%Y-%m')
        sms_file = SMS_STORAGE_DIR / f"sms-inbox-{current_month}.json"

        # Ensure storage directory exists
        SMS_STORAGE_DIR.mkdir(parents=True, exist_ok=True)

        # Load existing SMS (if file exists)
        existing_sms = []
        if sms_file.exists():
            try:
                existing_sms = json.loads(sms_file.read_text())
                if not isinstance(existing_sms, list) or not all(isinstance(m, dict) for m in existing_sms):
                    raise ValueError("not a list of SMS")
            except ValueError as e:  # includes JSONDecodeError and UnicodeDecodeError
                # Keep the damaged file: it may still hold readable SMS
                backup = sms_file.with_name(f"{sms_file.name}.corrupt-{datetime.now():%Y%m%dT%H%M%S}")
                sms_file.rename(backup)
                logger.error(f"SMS archive {sms_file} is corrupt ({e}). Kept as {backup.name}, starting a new archive")
                existing_sms = []

        # Convert SMSMessage to dict + encrypt content
        new_sms = []
        for sms in sms_list:
            sms_dict = asdict(sms)
            sms_dict['content'] = encrypt_sms_content(sms_dict['content'], encryption_key)
            new_sms.append(sms_dict)

        # Merge (avoid duplicates by content hash - robust against ID reset)
        existing_hashes = {compute_sms_hash_dict(msg) for msg in existing_sms}
        added_count = 0
        for sms in new_sms:
            sms_hash = compute_sms_hash_dict(sms)
            if sms_hash not in existing_hashes:
                existing_sms.append(sms)
                existing_hashes.add(sms_hash)  # Prevent duplicates within batch
                added_count += 1

        # Atomic write (temp file + rename)
        temp_file = sms_file.with_suffix('.tmp')
        temp_file.write_text(json.dumps(existing_sms, indent=2, ensure_ascii=False))
        temp_file.replace(sms_file)

        logger.info(f"Archived {added_count}/{len(new_sms)} SMS to {sms_file} (hash-deduplicated)")
        return True

    except OSError as e:
        logger.error(f"Failed to save SMS to JSON: {e}")
        return False

class StateFileError(Exception):
    """The state file exists, but its content is not a usable state."""

def load_state() -> SMSPollerState:
    """
    Load SMS poller state from JSON file.

    Returns:
        SMSPollerState: Loaded state or default if file doesn't exist

    Raises:
        StateFileError: If the file is corrupted. An empty default state would
            make every SMS in the inbox count as new, and the next save would
            overwrite the damaged file.
        OSError: If the file cannot be read

    Notes:
        Ensures state directory exists.
    """
    # Ensure state directory exists
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

    if not STATE_FILE.exists():
        logger.info("No state file found, initializing new state")
        return SMSPollerState()

    try:
        data = json.loads(STATE_FILE.read_text())
    except ValueError as e:  # JSONDecodeError or UnicodeDecodeError
        raise StateFileError(f"invalid JSON: {e}") from e

    # Every version has written last_processed_sms_id, so its absence is damage, not an old format
    if not isinstance(data, dict) or 'last_processed_sms_id' not in data:
        raise StateFileError("not a poller state")

    # Migration: Add new fields if missing (v1.0 -> v1.1)
    if 'processed_hashes' not in data:
        data['processed_hashes'] = []
        logger.info("Migrated state: added processed_hashes field")

    if 'max_sms_id_seen' not in data:
        # Initialize with current last_processed_sms_id
        data['max_sms_id_seen'] = data['last_processed_sms_id']
        logger.info("Migrated state: added max_sms_id_seen field")

    # Convert dict to dataclass (handles missing fields gracefully)
    state = SMSPollerState(**{k: v for k, v in data.items() if k in SMSPollerState.__dataclass_fields__})

    # The defaults carry the expected types; JSON may hold a float field as an integer
    for name, default in asdict(SMSPollerState()).items():
        expected = (int, float) if isinstance(default, float) else type(default)
        if not isinstance(getattr(state, name), expected):
            raise StateFileError(f"field {name} has the wrong type")

    logger.debug(f"Loaded state: last_processed_sms_id={state.last_processed_sms_id}, total={state.total_sms_received}")
    return state

def save_state(state: SMSPollerState) -> bool:
    """
    Save SMS poller state to JSON file (atomic write).

    Args:
        state: SMSPollerState to save

    Returns:
        bool: True if save successful

    Notes:
        Uses atomic write pattern (temp file + rename) to prevent corruption.
        Creates parent directory if needed.
    """
    try:
        # Ensure state directory exists
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

        # Atomic write pattern: write to temp, then rename
        temp_file = STATE_FILE.with_suffix('.tmp')
        temp_file.write_text(json.dumps(asdict(state), indent=2))
        temp_file.replace(STATE_FILE)

        logger.debug(f"State saved: last_processed_sms_id={state.last_processed_sms_id}")
        return True
    except OSError as e:
        logger.error(f"Failed to save state: {e}")
        return False

async def poll_sms() -> int:
    """
    Poll modem for new SMS and process them.

    Returns:
        Exit code:
            0: No new SMS
            1: Error (authentication failed, API error)
            2: New SMS forwarded (triggers Telegram alert in wrapper)
            130: Interrupted by signal (SIGTERM/SIGINT)

    Flow:
        1. Check for shutdown signal (early exit)
        2. Login to modem (authenticated session)
        3. Fetch SMS list from API
        4. Load current state (last_processed_sms_id)
        5. Filter NEW SMS (id > last_processed_sms_id)
        6. Save new SMS to monthly JSON file
        7. Update state with latest SMS
        8. Return exit code (2 if new SMS, 0 if none)
    """
    # Check for shutdown signal before starting
    if shutdown_requested:
        logger.info("Shutdown requested before polling, exiting")
        return 130

    # Load current state
    state = load_state()

    logger.info(f"Last processed SMS ID: {state.last_processed_sms_id}, "
                f"Max ID seen: {state.max_sms_id_seen}, "
                f"Hashes tracked: {len(state.processed_hashes)}")

    # Load encryption key (if enabled)
    encryption_key = get_encryption_key()
    if encryption_key:
        logger.info("Encryption enabled")

    # Load retry config from ENV
    retry_enabled = os.getenv("SMS_RETRY_ENABLED", "true").lower() == "true"
    max_attempts = int(os.getenv("SMS_RETRY_MAX_ATTEMPTS", "3"))
    initial_delay = float(os.getenv("SMS_RETRY_INITIAL_DELAY", "5"))
    max_delay = float(os.getenv("SMS_RETRY_MAX_DELAY", "60"))

    # Use CookieJar for session management (needed for authentication)
    jar = aiohttp.CookieJar(unsafe=True)

    try:
        async with aiohttp.ClientSession(cookie_jar=jar) as session:
            # Wrap login + fetch in retry logic (if enabled)
            if retry_enabled:
                logger.info(f"Retry enabled: max_attempts={max_attempts}")

                async def login_and_fetch():
                    """Combined operation for retry (login + fetch SMS)."""
                    await login(session)
                    logger.info("Login successful")
                    return await fetch_sms_list(session)

                sms_list = await retry_with_backoff(
                    login_and_fetch,
                    max_attempts=max_attempts,
                    initial_delay=initial_delay,
                    max_delay=max_delay
                )
            else:
                # Original behavior (no retry)
                logger.info("Retry disabled")
                logger.info("Logging in to modem...")
                await login(session)
                logger.info("Login successful")

                # Fetch SMS list
                sms_list = await fetch_sms_list(session)

            # Check for shutdown signal after HTTP requests
            if shutdown_requested:
                logger.info("Shutdown requested after fetch, exiting")
                return 130

            if not sms_list:
                # No SMS in inbox
                state.mark_check()
                if not save_state(state):
                    logger.error("Critical: Failed to save state")
                    return 1
                logger.info("No SMS in modem inbox")
                return 0

            # Filter NEW SMS (hash-based deduplication)
            new_sms = [sms for sms in sms_list if is_new_sms(sms, state)]

            if not new_sms:
                # No new SMS since last check
                state.mark_check()
                if not save_state(state):
                    logger.error("Critical: Failed to save state")
                    return 1
                logger.info(f"No new SMS (all {len(sms_list)} already processed)")
                return 0

            # Process new SMS
            logger.info(f"Found {len(new_sms)} new SMS")

            # Save to monthly JSON file (encrypted)
            if not save_sms_to_json(new_sms, encryption_key):
                logger.warning("Failed to save SMS to JSON archive (non-critical)")

            # Update state and queue every SMS for Telegram, in inbox order
            for sms in new_sms:
                # Never log the text: it holds one-time codes, and the journal is not encrypted
                logger.info(f"  SMS #{sms.id} from {sms.number} ({len(sms.content)} characters)")
                state.update_with_new_sms(sms, encryption_key)

            # Save updated state
            if not save_state(state):
                logger.error("Critical: Failed to save state after processing SMS")
                return 1

            logger.info(f"Processed {len(new_sms)} new SMS, last_id={state.last_processed_sms_id}")

            # Exit code 2 signals "new SMS" to Bash wrapper
            return 2

    except aiohttp.ClientResponseError as e:
        logger.error(e.message)
        return 1
    except aiohttp.ClientError as e:
        logger.error(f"Network error: {e}")
        return 1
    except json.JSONDecodeError as e:
        logger.error(f"Invalid JSON response: {e}")
        return 1
    except Exception as e:
        logger.error(f"Failed to poll SMS: {e}")
        return 1

def show_status() -> int:
    """
    Display current SMS poller state.

    Returns:
        Exit code: 0 (a corrupt state file raises StateFileError, main() returns 1)
    """
    state = load_state()

    print("Netgear LM1200 SMS Poller Status")
    print(f"{'='*40}")
    print(f"Last Processed SMS ID: {state.last_processed_sms_id}")
    print(f"Total SMS Received: {state.total_sms_received}")
    print(f"Waiting for Telegram: {len(state.pending_sms)}")

    if state.last_check > 0:
        last_check_str = datetime.fromtimestamp(state.last_check).strftime('%Y-%m-%d %H:%M:%S')
    else:
        last_check_str = "Never"
    print(f"Last Check: {last_check_str}")

    if state.last_sms_timestamp > 0:
        last_sms_str = datetime.fromtimestamp(state.last_sms_timestamp).strftime('%Y-%m-%d %H:%M:%S')
    else:
        last_sms_str = "Never"
    print(f"Last SMS: {last_sms_str}")

    if state.latest_sms:
        print("\nLatest SMS:")
        print(f"  From: {state.latest_sms.get('number', 'N/A')}")
        print(f"  Time: {state.latest_sms.get('time', 'N/A')}")
        print(f"  Text: {state.latest_sms.get('content', 'N/A')[:50]}...")

    return 0

def reset_state() -> int:
    """
    Reset SMS poller state (emergency use).

    Returns:
        Exit code: 0 if success, 1 if failed
    """
    state = SMSPollerState()
    if save_state(state):
        logger.info("State reset successfully")
        print("State reset: last_processed_sms_id=0")
        return 0
    else:
        logger.error("Failed to reset state")
        return 1

def generate_encryption_key() -> int:
    """
    Generate new Fernet encryption key for SMS storage.

    Returns:
        Exit code: 0 (always successful), 1 (cryptography not available)
    """
    if not ENCRYPTION_AVAILABLE:
        print("ERROR: cryptography module not available")
        print()
        print("Install with:")
        print("  pip install cryptography>=42.0.0")
        print("  # or: apt install python3-cryptography")
        return 1

    key = Fernet.generate_key()

    print("Generated Fernet encryption key:")
    print(key.decode('ascii'))
    print()
    print("Save this key securely:")
    print("  sudo sh -c 'echo \"<KEY>\" > /etc/netgear-sms-gateway/.encryption.key'")
    print("  sudo chmod 600 /etc/netgear-sms-gateway/.encryption.key")
    print()
    print("Then enable encryption in config.env:")
    print("  SMS_ENCRYPTION_ENABLED=true")

    return 0

async def health_check() -> int:
    """
    Perform health check and return status code.

    Returns:
        0: HEALTHY (recent check, state valid)
        1: DEGRADED (stale state, minor issues)
        2: DOWN (state missing/corrupt, modem unreachable)
    """
    # Configuration
    stale_threshold = int(os.getenv("HEALTH_CHECK_STALE_THRESHOLD", "1800"))
    ping_modem = os.getenv("HEALTH_CHECK_PING_MODEM", "false").lower() == "true"

    # 1. Check state file existence and validity
    if not STATE_FILE.exists():
        print("DOWN: State file missing")
        return 2

    try:
        state = load_state()
    except Exception as e:
        print(f"DOWN: State file corrupt ({e})")
        return 2

    # 2. Check state staleness (last_check timestamp)
    now = time.time()
    time_since_check = now - state.last_check

    if time_since_check > stale_threshold:
        print(f"DEGRADED: Stale state (last check {int(time_since_check)}s ago, threshold {stale_threshold}s)")
        return 1

    # 3. Optional: Ping modem to verify reachability
    if ping_modem:
        try:
            jar = aiohttp.CookieJar(unsafe=True)
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(cookie_jar=jar, timeout=timeout) as session:
                async with session.get(f"http://{NETGEAR_IP}/", allow_redirects=False) as _:
                    pass  # Any HTTP response = modem reachable
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            print(f"DEGRADED: Modem unreachable ({e})")
            return 1

    # All checks passed
    last_check_ago = int(time_since_check)
    print(f"HEALTHY: Last check {last_check_ago}s ago, {state.total_sms_received} SMS received")
    return 0

async def list_sms() -> int:
    """
    List all SMS in modem inbox (debug mode).

    Returns:
        Exit code: 0 if success, 1 if failed
    """
    jar = aiohttp.CookieJar(unsafe=True)

    try:
        async with aiohttp.ClientSession(cookie_jar=jar) as session:
            # Login
            await login(session)
            logger.info("Login successful")

            # Fetch SMS
            sms_list = await fetch_sms_list(session)

            if not sms_list:
                print("No SMS in modem inbox")
                return 0

            print(f"\nSMS Inbox ({len(sms_list)} messages):")
            print(f"{'='*60}")

            for sms in sms_list:
                print(f"ID: {sms.id}")
                print(f"From: {sms.number}")
                print(f"Time: {sms.time}")
                print(f"Read: {'Yes' if sms.read else 'No'}")
                print(f"Text: {sms.content}")
                print(f"{'-'*60}")

            return 0

    except Exception as e:
        logger.error(f"Failed to list SMS: {e}")
        return 1

def main() -> int:
    """
    Main entry point with CLI argument parsing.

    Returns:
        Exit code (0=no_new_sms, 1=error, 2=new_sms_forwarded, 130=SIGINT)
    """
    parser = argparse.ArgumentParser(
        description="Netgear LM1200 SMS Poller",
        epilog="""
Examples:
  %(prog)s check                  # Poll for new SMS (standard mode)
  %(prog)s status                 # Show current state
  %(prog)s reset                  # Reset state (emergency)
  %(prog)s list                   # List all SMS in modem inbox
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter
    )

    parser.add_argument(
        'action',
        choices=['check', 'status', 'reset', 'list', 'generate-key', 'health'],
        nargs='?',
        default='check',
        help='Action to perform (default: check)'
    )

    args = parser.parse_args()

    try:
        # Handle actions
        if args.action == 'check':
            return asyncio.run(poll_sms())
        elif args.action == 'status':
            return show_status()
        elif args.action == 'reset':
            return reset_state()
        elif args.action == 'list':
            return asyncio.run(list_sms())
        elif args.action == 'generate-key':
            return generate_encryption_key()
        elif args.action == 'health':
            return asyncio.run(health_check())
        else:
            logger.error(f"Unknown action: {args.action}")
            return 1

    except KeyboardInterrupt:
        logger.warning("\nInterrupted by user")
        return 130
    except StateFileError as e:
        logger.error(
            f"State file {STATE_FILE} is corrupt ({e}). It was left unchanged. "
            "Restore it from a backup or run 'reset', after which all SMS in the inbox count as new."
        )
        return 1
    except Exception as e:
        logger.exception(f"FATAL: Unexpected error: {e}")
        return 1

if __name__ == "__main__":
    sys.exit(main())
