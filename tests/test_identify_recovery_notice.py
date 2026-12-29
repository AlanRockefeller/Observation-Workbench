import json
import unittest

from observation_workbench.services.identify_recovery_notice import (
    MAX_LISTED,
    build_recovery_notice,
    pending_items,
    rows_to_check,
)

ME = "alan_rockefeller"


def row(action_id, state, action_type="reviewed", parent=None, login=ME, **extra):
    return {
        "local_action_id": action_id,
        "account_login": login,
        "observation_id": 412922540,
        "observation_uuid": "u",
        "action_type": action_type,
        "payload_json": json.dumps(extra.pop("payload", {})),
        "desired_state": 1 if action_type in {"reviewed", "favorite"} else None,
        "state": state,
        "created_at": 1796786391.0 + action_id,
        "parent_action_id": parent,
        **extra,
    }


class RecoveryNoticeTests(unittest.TestCase):
    def test_interrupted_review_with_retry_reads_as_one_safe_item(self):
        rows = [row(156, "ambiguous"), row(243, "queued", parent=156)]
        items = pending_items(rows)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].queued.local_action_id, 243)
        notice = build_recovery_notice(rows, login=ME, signed_in=True)
        self.assertEqual(notice.send_count, 1)
        self.assertIn("Mark reviewed on observation 412922540", notice.text)
        self.assertIn("may or may not have reached iNaturalist", notice.text)
        self.assertIn("A retry is ready to send", notice.text)
        self.assertIn("Send now is safe", notice.text)
        self.assertNotIn("Ambiguous", notice.text)

    def test_confirmed_retry_settles_the_uncertain_source(self):
        rows = [row(156, "ambiguous"), row(243, "confirmed", parent=156)]
        self.assertEqual(pending_items(rows), [])
        self.assertIsNone(build_recovery_notice(rows, login=ME, signed_in=True))
        self.assertEqual(rows_to_check(rows, ME), [])

    def test_identification_retry_warns_about_duplicates_without_showing_text(self):
        rows = [
            row(7, "ambiguous", "identification",
                payload={"taxon_id": 1725941, "body": "secret remark"}),
            row(8, "queued", "identification", parent=7,
                payload={"taxon_id": 1725941, "body": "secret remark"}),
        ]
        notice = build_recovery_notice(rows, login=ME, signed_in=True)
        self.assertIn("Identify as taxon #1725941", notice.text)
        self.assertIn("posts a duplicate", notice.text)
        self.assertNotIn("secret remark", notice.text)

    def test_withdrawal_retry_is_safe_to_send_again(self):
        payload = {"taxon_id": 1725941, "identification_uuid": "x"}
        rows = [
            row(7, "ambiguous", "withdraw_identification", payload=payload),
            row(8, "queued", "withdraw_identification", parent=7, payload=payload),
        ]
        notice = build_recovery_notice(rows, login=ME, signed_in=True)
        self.assertIn("Withdraw identification of taxon #1725941", notice.text)
        self.assertIn("Send now is safe", notice.text)
        self.assertNotIn("duplicate", notice.text)

    def test_second_retry_of_the_same_write_is_counted_out_and_left_paused(self):
        payload = {"body": "hello"}
        rows = [
            row(7, "ambiguous", "comment", payload=payload),
            row(8, "queued", "comment", parent=7, payload=payload),
            row(9, "queued", "comment", parent=7, payload=payload),
            row(12, "queued", login="someone_else"),
        ]
        notice = build_recovery_notice(rows, login=ME, signed_in=True)
        self.assertEqual(notice.send_ids, (8,))
        self.assertEqual(notice.send_count, 1)
        self.assertIn("1 more retry stays paused", notice.text)

    def test_branching_retries_offer_only_one_for_the_whole_write(self):
        payload = {"body": "hello"}
        rows = [
            row(1, "ambiguous", "comment", payload=payload),
            row(2, "ambiguous", "comment", parent=1, payload=payload),
            row(3, "queued", "comment", parent=1, payload=payload),
            row(4, "queued", "comment", parent=2, payload=payload),
        ]
        for ordered in (rows, rows[::-1]):
            notice = build_recovery_notice(ordered, login=ME, signed_in=True)
            self.assertEqual(notice.send_ids, (3,))
            self.assertEqual(notice.text.count("retry is ready"), 1)
            self.assertIn("1 more retry stays paused", notice.text)
        self.assertEqual(rows_to_check(rows, ME), [1, 2])
        # Confirming either branch settles the write for both.
        rows[2] = row(3, "confirmed", "comment", parent=1, payload=payload)
        self.assertEqual(pending_items(rows), [])

    def test_retries_of_an_untracked_write_are_still_offered_once(self):
        rows = [
            row(1, "tracking_cancelled", "comment"),
            row(2, "queued", "comment", parent=1),
            row(3, "queued", "comment", parent=1),
        ]
        notice = build_recovery_notice(rows, login=ME, signed_in=True)
        self.assertEqual(notice.send_ids, (2,))
        self.assertIn("1 more retry stays paused", notice.text)

    def test_long_lists_are_cut_short_but_everything_is_counted(self):
        rows = [row(i, "queued") for i in range(1, 81)]
        notice = build_recovery_notice(rows, login=ME, signed_in=True)
        self.assertEqual(notice.text.count("Mark reviewed on observation"), MAX_LISTED)
        self.assertIn("and 70 more", notice.text)
        self.assertIn("In all, 80 can be sent now", notice.text)
        self.assertEqual(notice.send_count, 80)
        self.assertLess(len(notice.text.splitlines()), 20)

    def test_checked_mismatch_says_it_did_not_go_through(self):
        rows = [row(156, "ambiguous", verification_status="mismatched")]
        notice = build_recovery_notice(rows, login=ME, signed_in=True, checked_ids={156})
        self.assertIn("iNaturalist shows it didn't go through", notice.text)

    def test_other_account_and_signed_out(self):
        rows = [row(1, "queued", login="someone_else")]
        notice = build_recovery_notice(rows, login=ME, signed_in=True)
        self.assertIn("sign in as someone_else", notice.text)
        self.assertEqual(notice.send_count, 0)
        self.assertTrue(notice.needs_sign_in)
        mine = [row(2, "ambiguous")]
        self.assertEqual(rows_to_check(mine, ""), [])
        notice = build_recovery_notice(mine, login="", signed_in=False)
        self.assertIn("Sign in to iNaturalist", notice.text)

    def test_nothing_to_report_for_finished_rows(self):
        rows = [row(1, "confirmed"), row(2, "cancelled"), row(3, "tracking_cancelled")]
        self.assertIsNone(build_recovery_notice(rows, login=ME, signed_in=True))

    def test_rows_to_check_only_uncertain_rows_of_this_account(self):
        rows = [
            row(1, "ambiguous"),
            row(2, "submitted_unverified", "comment"),
            row(3, "ambiguous", login="other"),
            row(4, "queued"),
            row(5, "failed_retryable"),
        ]
        self.assertEqual(rows_to_check(rows, ME.upper()), [1, 2])


if __name__ == "__main__":
    unittest.main()
