"""Consistent batch progress without confusing retries with failed sections."""

from time import perf_counter


class QuestionProgress:
    def __init__(self, logger, total, client, *, source_lang=None, mode="single"):
        self.logger, self.total, self.client = logger, total, client
        self.processed = self.successful = self.failed = self.recovered = self.calls = 0
        self.started = perf_counter()
        self.before = self._request_stats()
        language = {1: "Arabic", 2: "English"}.get(source_lang, "unspecified")
        logger.info("=" * 80)
        logger.info("QUESTION GENERATION STARTED | Mode: %s | Language: %s", mode, language)
        logger.info("Total items planned: %d | Initial model calls planned: %d", total, total)
        logger.info("Retries may add model calls and HTTP attempts; exact request total is not known upfront.")

    def _request_stats(self):
        stats = getattr(self.client, "request_stats", None)
        if isinstance(stats, dict) and all(type(stats.get(k)) is int for k in ("requests", "complete_payloads", "failed_requests")):
            return {k: stats[k] for k in ("requests", "complete_payloads", "failed_requests")}
        return None

    def start_item(self, section):
        self.item_before = self._request_stats()
        self.logger.info("Processing item %d/%d: %s", self.processed + 1, self.total, section)

    def model_call(self, attempt, maximum, budget):
        self.calls += 1
        self.logger.info("Question model call %d | Item %d/%d | Validation attempt %d/%d | max_tokens=%d",
                         self.calls, self.processed + 1, self.total, attempt, maximum, budget)

    def record(self, success, *, attempts=1):
        self.processed += 1
        self.successful += int(success)
        self.failed += int(not success)
        after = self._request_stats()
        http_retry = self.item_before is not None and after is not None and after["requests"] - self.item_before["requests"] > 1
        self.recovered += int(success and (attempts > 1 or http_retry))
        rate = self.successful / self.processed * 100
        self.logger.info("Item %d/%d completed | Success: %d | Failed: %d | Rate: %.1f%% | Recovered: %d | Model calls: %d",
                         self.processed, self.total, self.successful, self.failed, rate, self.recovered, self.calls)

    def finish(self, *, stopped=False):
        rate = self.successful / self.processed * 100 if self.processed else 0
        fail_rate = self.failed / self.processed * 100 if self.processed else 0
        self.logger.info("=" * 80)
        self.logger.info("QUESTION GENERATION %s", "STOPPED" if stopped else "COMPLETED")
        self.logger.info("Total items processed: %d | Planned: %d | Remaining: %d", self.processed, self.total, self.total - self.processed)
        self.logger.info("Successful: %d (%.1f%%) | Failed: %d (%.1f%%) | Recovered after retry: %d",
                         self.successful, rate, self.failed, fail_rate, self.recovered)
        self.logger.info("Question model calls: %d | Elapsed: %.2f seconds", self.calls, perf_counter() - self.started)
        after = self._request_stats()
        if self.before is not None and after is not None:
            delta = {k: after[k] - self.before[k] for k in self.before}
            self.logger.info("Batch HTTP attempts: %d | Complete payloads: %d | Failed requests: %d | Client retries: %d",
                             delta["requests"], delta["complete_payloads"], delta["failed_requests"], max(0, delta["requests"] - self.calls))
        self.logger.info("Section success is measured after question validation, not merely receipt of a payload.")
        self.logger.info("=" * 80)
