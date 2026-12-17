from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.top_farm_core.tests.common import FarmCommon


@tagged('post_install', '-at_install')
class TestHouseMortality(FarmCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.config = cls.env['farm.mortality.config']._get_config(cls.company)
        cls.config.write({'daily_mortality_threshold_pct': 100.0, 'min_dead_count': 0})

    def _die(self, flock, house, birds):
        log = self.env['farm.mortality.log'].create({
            'location_id': house.id, 'bird_product_id': flock.product_id.id, 'lot_id': flock.id,
            'dead_bird_count': birds})
        log.action_submit()
        return log

    def test_broiler_batch_lost_to_the_last_bird(self):
        """T4: a batch that died out is closed by hand before the shed takes the next one."""
        batch = self._place(self.broiler, 100, self.shed_3, "Batch 1")
        self._die(batch, self.shed_3, 60)
        with self.assertRaisesRegex(UserError, "still has 40 live birds"):
            batch.action_close_broiler_batch()
        last = self._die(batch, self.shed_3, 40)
        self._assertStatus(self.shed_3, 'cleanup_required', "Close Batch")
        with self.assertRaisesRegex(UserError, "cleanup is required"):
            self._place(self.broiler, 100, self.shed_3, "Batch 2")
        batch.action_close_broiler_batch()
        self._assertStatus(self.shed_3, 'available')
        # a closed batch takes no new log, and no bird back on top of its settled cost pool
        with self.assertRaisesRegex(UserError, "Batch 1 is Closed"):
            self._die(batch, self.shed_3, 1)
        with self.assertRaisesRegex(UserError, "Batch 1 is Closed"):
            last._do_reverse("Counted twice")

    def test_waiting_log_holds_the_house(self):
        """T7: a log waiting for the manager holds the house even when the birds are gone."""
        flock = self._place_layers_in_cages("Flock 1", self.cage_1)
        self.config.daily_mortality_threshold_pct = 1.0
        log = self._die(flock, self.cage_1, 50)
        self.assertEqual(log.state, 'waiting_approval')
        self._transfer((flock, 100, self.cage_1, self.customer))
        self._assertStatus(self.cage_1, 'cleanup_required', log.name)
        following = self._place(self.layer, 100, self.nursery_1, "Flock 2")
        with self.assertRaisesRegex(UserError, f"{log.name} of Flock 1 is waiting for approval"):
            self._transfer((following, 100, self.nursery_1, self.cage_1))
        log._do_reject("The hens were sold")
        self._transfer((following, 100, self.nursery_1, self.cage_1))

    def test_spent_flock_is_scrapped_to_zero(self):
        """T5: the last hens of a spent flock can still die, which frees the cage."""
        flock = self._place_layers_in_cages("Flock 1", self.cage_1)
        flock.action_mark_spent()
        self._die(flock, self.cage_1, 99)
        self._assertStatus(self.cage_1, 'occupied')
        last = self._die(flock, self.cage_1, 1)
        self._assertStatus(self.cage_1, 'available')
        # a log entered by mistake is still reversed on a spent flock...
        last._do_reverse("The hen is alive")
        self._assertStatus(self.cage_1, 'occupied', "1 live birds of Flock 1")
        last = self._die(flock, self.cage_1, 1)
        # ... until another flock has the cage
        following = self._place(self.layer, 100, self.nursery_1, "Flock 2")
        self._transfer((following, 100, self.nursery_1, self.cage_1))
        with self.assertRaisesRegex(UserError, "Cage B1 cannot take Flock 1"):
            last._do_reverse("The hen is alive")
