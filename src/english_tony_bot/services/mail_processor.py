"""One serialized fetch/save/analyze/draft/deliver workflow for all callers."""

import asyncio
import logging
from threading import Lock

from .mail_classifier import MailAnalysis
from .mail_reply_drafter import MailReplyDraft
from .mail_rendering import _compact, _date, _mail_block, send_text

# Keep one existing, privacy-safe diagnostic channel for the mail pipeline.
logger = logging.getLogger("english_tony_bot.mail_handlers")


class MailChecker:
    def __init__(self, gateway, store, classifier=None, drafter=None):
        self.gateway = gateway
        self.store = store
        self._lock = Lock()
        self.classifier = classifier
        self.drafter = drafter
        self.delivery_lock = asyncio.Lock()

    def prepare(self):
        with self._lock:
            mailbox, messages = self.gateway.fetch_new(self.store.known_uids)
            new = self.store.save_new(mailbox, messages, request_analysis=self.classifier is not None)
            pending = self.store.pending(
                mailbox, preferred_uids=[mail.uid for mail in new], include_drafts=self.drafter is not None,
            ) if self.classifier else self.store.pending_delivery(mailbox, preferred_uids=[mail.uid for mail in new])
            return mailbox, new, pending

    def check(self):
        return self.prepare()[1]


async def _analysis(checker, mailbox, mail):
    try:
        if mail["ai_analyzed_at"]:
            return MailAnalysis.from_dict({
                "category": mail["ai_category"], "priority": mail["ai_priority"],
                "summary": mail["ai_summary"], "suggested_action": mail["ai_suggested_action"],
            })
        analysis = await checker.classifier.classify(mail)
        await asyncio.to_thread(checker.store.save_analysis, mailbox, mail["uid"], analysis, checker.classifier.model)
        return analysis
    except Exception as error:
        logger.warning("Mail analysis failed (%s)", type(error).__name__)
        return None


async def _reply_draft(checker, mailbox, mail, analysis):
    try:
        if mail["reply_drafted_at"]:
            return MailReplyDraft.from_dict({"reply_text": mail["reply_draft"]})
        await asyncio.to_thread(checker.store.request_reply_draft, mailbox, mail["uid"])
        draft = await checker.drafter.draft(mail, analysis)
        await asyncio.to_thread(checker.store.save_reply_draft, mailbox, mail["uid"], draft, checker.drafter.model)
        return draft
    except Exception as error:
        logger.warning("Mail reply draft failed (%s)", type(error).__name__)
        return None


async def _mark_presented(checker, mailbox, uid):
    try:
        await asyncio.to_thread(checker.store.mark_presented, mailbox, uid)
    except Exception as error:
        logger.warning("Mail presentation state failed (%s)", type(error).__name__)


class MailProcessor:
    def __init__(self, checker):
        self.checker = checker

    async def process(self, send, *, automatic=False, stopping=None):
        checker = self.checker
        async with checker.delivery_lock:
            if stopping is not None and stopping():
                return
            try:
                mailbox, messages, pending = await asyncio.to_thread(checker.prepare)
            except Exception as error:
                logger.warning("Mail check failed (%s)", type(error).__name__)
                if not automatic:
                    await send("⚠️ Не удалось проверить почту.")
                return
            first_delivery_error = None
            if checker.classifier is not None:
                for mail in pending:
                    if stopping is not None and stopping():
                        break
                    try:
                        analysis = await _analysis(checker, mailbox, mail)
                        draft_expected = (checker.drafter is not None and analysis is not None
                                          and analysis.category == "question" and mail["ai_requested"] == 1)
                        draft = await _reply_draft(checker, mailbox, mail, analysis) if draft_expected else None
                        repeated_failure_notice = mail["telegram_presented_at"] is not None and (
                            (analysis is None and mail["ai_analyzed_at"] is None)
                            or (draft_expected and draft is None and mail["ai_analyzed_at"] is not None)
                        )
                        if automatic and repeated_failure_notice:
                            continue  # Retry AI silently instead of sending the same warning every minute.
                        await send_text(send, _mail_block(mail, analysis, draft, draft_expected=draft_expected))
                        await _mark_presented(checker, mailbox, mail["uid"])
                    except Exception as error:
                        logger.warning("Mail delivery failed (%s)", type(error).__name__)
                        first_delivery_error = first_delivery_error or error
                        # Other UIDs continue; no presentation timestamp on failed delivery.
                if not pending and not automatic:
                    await send_text(send, "📬 Новые письма: 0")
            else:
                if automatic:
                    # Deliver independently so a broken UID does not stop the batch.
                    batches = [[mail] for mail in pending]
                else:
                    batches = [pending]  # Retain the existing compact manual summary.
                for batch in batches:
                    if stopping is not None and stopping():
                        break
                    lines = [f"📬 Новые письма: {len(batch)}"]
                    for index, mail in enumerate(batch, 1):
                        sender = _compact(mail["from_name"] or mail["from_address"] or "Неизвестный отправитель", 100)
                        lines.append(f"\n{index}. {sender}\nТема: {_compact(mail['subject']) or '(без темы)'}\n{_date(mail['received_at'])}")
                    try:
                        await send_text(send, "\n".join(lines))
                        for mail in batch:
                            await _mark_presented(checker, mailbox, mail["uid"])
                    except Exception as error:
                        logger.warning("Mail delivery failed (%s)", type(error).__name__)
                        first_delivery_error = first_delivery_error or error
            if first_delivery_error is not None and not automatic:
                # Preserve manual error reporting after processing the other UIDs.
                raise first_delivery_error
