"""Thread-safe non-blocking Telegram notification dispatcher."""

from __future__ import annotations

import queue
import threading
from typing import Optional

import requests

from utils.logger import get_logger

logger = get_logger("notifier")


class TelegramNotifier:
    """Dispatches Telegram alerts via a background worker thread."""

    def __init__(self, bot_token: str = "", chat_id: str = "", timeout_sec: float = 5.0) -> None:
        self.bot_token = (bot_token or "").strip()
        self.chat_id = (chat_id or "").strip()
        self.timeout_sec = timeout_sec
        self._queue: queue.Queue[Optional[str]] = queue.Queue()
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None

        if self.enabled:
            masked_chat = f"...{self.chat_id[-4:]}" if len(self.chat_id) > 4 else self.chat_id
            logger.info("Telegram notifications ENABLED (chat_id=%s)", masked_chat)
            self._worker = threading.Thread(
                target=self._run_worker,
                name="telegram-notifier",
                daemon=True,
            )
            self._worker.start()
        else:
            logger.info("Telegram notifications DISABLED (TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set)")

    @property
    def enabled(self) -> bool:
        """Return True when both bot token and chat ID are configured."""
        return bool(self.bot_token and self.chat_id)

    def reconfigure(self, bot_token: str = "", chat_id: str = "") -> None:
        """Update Telegram credentials at runtime and start worker thread if newly enabled."""
        self.bot_token = (bot_token or "").strip()
        self.chat_id = (chat_id or "").strip()
        if self.enabled:
            if self._worker is None or not self._worker.is_alive():
                self._stop_event.clear()
                self._worker = threading.Thread(
                    target=self._run_worker,
                    name="telegram-notifier",
                    daemon=True,
                )
                self._worker.start()
            masked_chat = f"...{self.chat_id[-4:]}" if len(self.chat_id) > 4 else self.chat_id
            logger.info("Telegram notifications ENABLED (chat_id=%s)", masked_chat)
        else:
            logger.info("Telegram notifications DISABLED")

    def send_async(self, message: str, prefix: str = "") -> None:
        """Enqueue a Telegram notification without blocking the caller."""
        text = f"{prefix}{message}".strip()
        if not text or not self.enabled:
            return
        self._queue.put(text)

    def send_sync(self, message: str) -> bool:
        """Send a Telegram message synchronously and return success status."""
        if not self.enabled:
            return False

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            resp = requests.post(url, json=payload, timeout=self.timeout_sec)
            if resp.status_code == 200:
                return True
            logger.warning("Telegram API returned %s: %s", resp.status_code, resp.text[:200])
            return False
        except Exception as exc:
            logger.warning("Telegram send error: %s", exc)
            return False

    def _run_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                self._queue.task_done()
                break
            self.send_sync(item)
            self._queue.task_done()

    def stop(self) -> None:
        """Stop background dispatcher cleanly."""
        self._stop_event.set()
        if self._worker is not None and self._worker.is_alive():
            self._queue.put(None)
            self._worker.join(timeout=2.0)
