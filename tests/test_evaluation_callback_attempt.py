import unittest

from scripts.evaluation_callback_attempt import next_attempt


def job(job_id: int, conclusion: str, name: str = "evaluation_state") -> dict:
    return {"id": job_id, "name": name, "conclusion": conclusion}


class NextAttemptTests(unittest.TestCase):
    def test_first_run_attempt_sends_attempt_one(self) -> None:
        self.assertEqual(next_attempt([]), 1)

    def test_unrecorded_earlier_attempts_do_not_count(self) -> None:
        # Held, cancelled or failed callbacks recorded nothing.
        earlier = [[job(1, "failure")], [job(2, "cancelled")], [job(3, "skipped")]]
        self.assertEqual(next_attempt(earlier), 1)

    def test_each_recorded_completion_advances_the_attempt(self) -> None:
        # Run 50372137694: attempt 1 recorded a retryable failure, attempt 2
        # was cancelled, attempt 3 must send attempt 2.
        earlier = [[job(10, "success"), job(11, "failure", "evaluate")], [job(20, "cancelled")]]
        self.assertEqual(next_attempt(earlier), 2)

    def test_jobs_copied_into_later_attempts_count_once(self) -> None:
        earlier = [[job(10, "success")], [job(10, "success")], [job(30, "success")]]
        self.assertEqual(next_attempt(earlier), 3)

    def test_other_jobs_are_ignored(self) -> None:
        self.assertEqual(next_attempt([[job(1, "success", "archive_state")]]), 1)


if __name__ == "__main__":
    unittest.main()
