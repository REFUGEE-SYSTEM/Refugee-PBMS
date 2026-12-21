import unittest
from unittest.mock import MagicMock, patch

from openg2p_bg_task_celery_workers.tasks.entitlement_summary_worker import (
    count_entitled_beneficiaries,
    entitlement_summary_worker,
)
from openg2p_pbms_models.models import StatusEnum


class TestEntitlementSummaryWorker(unittest.TestCase):
    def _make_sessions(self, beneficiary_list, batches):
        bg_session = MagicMock()
        bg_session.query.return_value.filter.return_value.all.return_value = batches

        sr_session = MagicMock()

        pbms_session = MagicMock()
        pbms_session.query.return_value.filter.return_value.first.return_value = beneficiary_list
        pbms_session.query.return_value.filter.return_value.one_or_none.return_value = ("refugees",)

        def make_cm(sess):
            cm = MagicMock()
            cm.__enter__.return_value = sess
            cm.__exit__.return_value = False
            return cm

        return bg_session, sr_session, pbms_session, make_cm

    def test_count_entitled_beneficiaries_deduplicates_and_filters_positive(self):
        bg_session = MagicMock()
        bg_session.query.return_value.filter.return_value.all.return_value = [
            MagicMock(
                registrant_details=[
                    {"registrant_id": "r1", "entitlement": {"2": 20.0}},
                    {"registrant_id": "r2", "entitlement": {"2": 0.0}},
                    {"registrant_id": "r1", "entitlement": {"2": 20.0}},
                    {"registrant_id": "r3", "entitlement": {"2": 10.0, "3": 5.0}},
                ]
            )
        ]
        self.assertEqual(count_entitled_beneficiaries("bl-1", bg_session), 2)

    @patch("openg2p_bg_task_celery_workers.tasks.entitlement_summary_worker.RegistryFactory")
    @patch("openg2p_bg_task_celery_workers.tasks.entitlement_summary_worker.sessionmaker")
    def test_worker_updates_entitlement_count_on_success(self, mock_sm, mock_factory):
        bl = MagicMock(
            id=8,
            program_id=11,
            beneficiary_list_id="bl-uuid-8",
            entitlement_number_of_attempts=0,
            number_of_entitlements_processed=0,
        )
        bg_session, sr_session, pbms_session, make_cm = self._make_sessions(bl, [])
        mock_sm.side_effect = [
            lambda: make_cm(bg_session),
            lambda: make_cm(sr_session),
            lambda: make_cm(pbms_session),
        ]
        mock_adapter = MagicMock()
        mock_adapter.compute_entitlement_statistics.return_value = 19
        mock_factory.get_registry_class.return_value = mock_adapter

        entitlement_summary_worker(8)

        self.assertEqual(bl.number_of_entitlements_processed, 19)
        self.assertEqual(bl.entitlement_process_status, StatusEnum.complete.value)
        self.assertEqual(bl.entitlement_number_of_attempts, 1)
        pbms_session.commit.assert_called_once()

    @patch("openg2p_bg_task_celery_workers.tasks.entitlement_summary_worker.RegistryFactory")
    @patch("openg2p_bg_task_celery_workers.tasks.entitlement_summary_worker.sessionmaker")
    def test_worker_handles_zero_entitlements(self, mock_sm, mock_factory):
        bl = MagicMock(
            id=9,
            program_id=11,
            beneficiary_list_id="bl-uuid-zero",
            entitlement_number_of_attempts=0,
            number_of_entitlements_processed=5,
        )
        bg_session, sr_session, pbms_session, make_cm = self._make_sessions(bl, [])
        mock_sm.side_effect = [
            lambda: make_cm(bg_session),
            lambda: make_cm(sr_session),
            lambda: make_cm(pbms_session),
        ]
        mock_adapter = MagicMock()
        mock_adapter.compute_entitlement_statistics.return_value = 0
        mock_factory.get_registry_class.return_value = mock_adapter

        entitlement_summary_worker(9)

        self.assertEqual(bl.number_of_entitlements_processed, 0)
        self.assertEqual(bl.entitlement_process_status, StatusEnum.complete.value)

    @patch("openg2p_bg_task_celery_workers.tasks.entitlement_summary_worker.RegistryFactory")
    @patch("openg2p_bg_task_celery_workers.tasks.entitlement_summary_worker.sessionmaker")
    def test_worker_retry_does_not_double_count(self, mock_sm, mock_factory):
        bl = MagicMock(
            id=8,
            program_id=11,
            beneficiary_list_id="bl-uuid-8",
            entitlement_number_of_attempts=0,
            number_of_entitlements_processed=0,
        )
        bg_session, sr_session, pbms_session, make_cm = self._make_sessions(bl, [])
        mock_adapter = MagicMock()
        mock_adapter.compute_entitlement_statistics.return_value = 19
        mock_factory.get_registry_class.return_value = mock_adapter

        for _ in range(2):
            mock_sm.side_effect = [
                lambda: make_cm(bg_session),
                lambda: make_cm(sr_session),
                lambda: make_cm(pbms_session),
            ]
            entitlement_summary_worker(8)

        self.assertEqual(bl.number_of_entitlements_processed, 19)
        self.assertEqual(bl.entitlement_number_of_attempts, 2)


if __name__ == "__main__":
    unittest.main()
