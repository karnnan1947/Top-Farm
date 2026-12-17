from datetime import timedelta

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.top_farm_core.tests.common import FarmCommon


@tagged('post_install', '-at_install')
class TestHouseCleanup(FarmCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        consumption = cls.env['stock.location'].create({'name': "Consumption", 'usage': 'inventory'})
        egg_store = cls.env['stock.location'].create({'name': "Egg Store", 'location_id': cls.stock.id})
        (cls.cage_1 | cls.cage_2 | cls.cage_3).farm_egg_location_id = egg_store
        average = cls.env['product.category'].create({'name': "Average", 'property_cost_method': 'average'})
        kg = cls.env.ref('uom.product_uom_kgm')
        cls.feed = cls.env['product.product'].create({
            'name': "Layer Mash", 'is_storable': True, 'uom_id': kg.id, 'farm_input_type': 'feed'})
        cls.env['stock.quant']._update_available_quantity(cls.feed, cls.stock, 10000)
        eggs = cls.env['product.product'].create({'name': "Large Egg", 'is_storable': True, 'tracking': 'lot'})
        meat, live_weight = cls.env['product.product'].create([{
            'name': name, 'is_storable': True, 'tracking': 'lot', 'uom_id': kg.id, 'categ_id': average.id,
        } for name in ("Broiler Meat", "Layer Live Weight")])
        cls.company.write({
            'farm_feed_consumption_location_id': consumption.id,
            'farm_medication_consumption_location_id': consumption.id,
            'farm_egg_large_product_id': eggs.id, 'farm_broiler_meat_product_id': meat.id,
            'farm_layer_meat_product_id': live_weight.id})

    def _feed(self, flock, house, confirm=True, **values):
        log = self.env['farm.feed.log'].create({
            'location_id': house.id, 'flock_lot_id': flock.id,
            'line_ids': [Command.create({
                'product_id': self.feed.id, 'source_location_id': self.stock.id, 'quantity': 10})], **values})
        if confirm:
            log.action_confirm()
        return log

    def _collect(self, flock, cage, **values):
        return self.env['farm.egg.collection'].create(
            {'cage_location_id': cage.id, 'flock_lot_id': flock.id, 'qty_large': 80, **values})

    def _harvest(self, flock, house, birds):
        self.env['farm.broiler.harvest.wizard'].create({
            'flock_lot_id': flock.id, 'location_id': house.id, 'birds_count': birds, 'average_weight': 2.0,
        }).action_confirm_harvest()

    def test_spent_flock(self):
        """T5: a spent flock takes no feed nor egg collection and holds its cages until its last hen is culled."""
        flock = self._place_layers_in_cages("Flock 1", self.cage_1, self.cage_2)
        feed, collection = self._feed(flock, self.cage_1, confirm=False), self._collect(flock, self.cage_1)
        flock.action_mark_spent()
        with self.assertRaisesRegex(UserError, "Flock 1 is Spent / Depleted"):
            feed.action_confirm()
        with self.assertRaisesRegex(UserError, "Flock 1 is Spent / Depleted"):
            collection.action_generate_split_manufacturing_orders()
        self.assertEqual((feed.state, collection.state), ('draft', 'draft'))
        collection.action_cancel()

        following = self._place(self.layer, 100, self.nursery_1, "Flock 2")
        self._harvest(flock, self.cage_1, 99)
        self._assertStatus(self.cage_1, 'occupied', "1 live birds of Flock 1 (Spent / Depleted)")
        with self.assertRaisesRegex(UserError, "Cage B1 cannot take Flock 2"):
            self._transfer((following, 100, self.nursery_1, self.cage_1))
        self._harvest(flock, self.cage_1, 1)
        self._assertStatus(self.cage_1, 'available')
        self._assertStatus(self.cage_2, 'occupied')
        self._transfer((following, 100, self.nursery_1, self.cage_1))

    def test_staged_feed_and_draft_collection(self):
        """T7: staged laying feed and draft egg collections hold the cage of a flock that has left it."""
        flock = self._place_layers_in_cages("Flock 1", self.cage_1)
        feed = self._feed(flock, self.cage_1, date=self.today - timedelta(days=1))
        collection = self._collect(flock, self.cage_1, date=self.today)
        self._transfer((flock, 100, self.cage_1, self.customer))
        self._assertStatus(self.cage_1, 'cleanup_required', feed.name, collection.name)
        following = self._place(self.layer, 100, self.nursery_1, "Flock 2")
        with self.assertRaisesRegex(UserError, "cleanup is required"):
            self._transfer((following, 100, self.nursery_1, self.cage_1))
        collection.action_cancel()
        with self.assertRaisesRegex(UserError, feed.name):
            self._transfer((following, 100, self.nursery_1, self.cage_1))
        # the nightly job still expenses the feed of a flock that is gone
        flock.action_mark_spent()
        self.env['farm.feed.log']._cron_reconcile_unharvested_feed()
        self.assertEqual(feed.state, 'reconciled')
        self._assertStatus(self.cage_1, 'available')
        self._transfer((following, 100, self.nursery_1, self.cage_1))

    def test_own_logs_do_not_hold_the_flock(self):
        flock = self._place_layers_in_cages("Flock 1", self.cage_1, self.cage_2)
        self._feed(flock, self.cage_1)
        self._collect(flock, self.cage_1)
        self._transfer((flock, 10, self.cage_2, self.cage_1))

    def test_broiler_harvest_frees_the_shed(self):
        """T4: the last harvest closes the batch by itself, so the shed is free at once."""
        batch = self._place(self.broiler, 100, self.shed_3, "Batch 1")
        batch.action_start_broiler_growing()
        self._feed(batch, self.shed_3)
        self._harvest(batch, self.shed_3, 60)
        self._assertStatus(self.shed_3, 'occupied', "40 live birds of Batch 1 (Harvesting)")
        self._harvest(batch, self.shed_3, 40)
        self.assertEqual(batch.flock_stage, 'closed')
        self._assertStatus(self.shed_3, 'available')
        self._place(self.broiler, 100, self.shed_3, "Batch 2")
