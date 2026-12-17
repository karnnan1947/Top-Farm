from datetime import timedelta

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import Form, tagged

from .common import FarmCommon


@tagged('post_install', '-at_install')
class TestHouseOccupancy(FarmCommon):

    # ------------------------------------------------------------------ T1, T2, T3: no second batch in a house
    def test_broiler_shed_overlap(self):
        """T1: WH/Stock -> Broiler Shed 3 while a batch lives in it."""
        first = self._place(self.broiler, 1000, self.shed_3, "16122026")
        hatchery = self._hatch(self.broiler, 500, "HATCH-2")
        second = self._create_flock("17122026", self.broiler)
        with self.assertRaisesRegex(UserError, r"Broiler Shed 3 cannot take 17122026.*1,000 live birds of 16122026"):
            self._transfer((hatchery, 500, self.stock, self.shed_3, second))
        self.assertEqual(self._birds(self.shed_3, first), 1000)
        self._transfer((hatchery, 500, self.stock, self.shed_4, second))
        self.assertEqual(self._birds(self.shed_4, second), 500)

    def test_broiler_shed_overlap_automatic_lots(self):
        self.company.farm_lot_generation_mode = 'auto'
        self._transfer((self._hatch(self.broiler, 1000, "H1"), 1000, self.stock, self.shed_3))
        batch = self.shed_3._get_flock_lots()
        # more chicks of the same arrival complete the batch while it is Brooding
        self._transfer((self._hatch(self.broiler, 200, "H2"), 200, self.stock, self.shed_3))
        self.assertEqual(self.shed_3._get_flock_lots(), batch)
        self.assertEqual(self._birds(self.shed_3, batch), 1200)
        # chicks of another arrival are another batch
        later = self._hatch(self.broiler, 200, "H3")
        later.farm_arrival_date = self.today + timedelta(days=2)
        with self.assertRaisesRegex(UserError, "a new broiler batch"):
            self._transfer((later, 200, self.stock, self.shed_3))
        # nor do chicks of the same arrival join a batch that is already Growing
        batch.action_start_broiler_growing()
        with self.assertRaisesRegex(UserError, "still holds 1,200 live birds"):
            self._transfer((self._hatch(self.broiler, 200, "H4"), 200, self.stock, self.shed_3))

    def test_brooding_nursery_overlap(self):
        """T2: WH/Stock -> Brooding Nursery 2 while a flock lives in it."""
        first = self._place(self.layer, 1000, self.nursery_2, "Chicks16122026")
        with self.assertRaisesRegex(UserError, "Brooding Nursery 2 cannot take Second"):
            self._place(self.layer, 500, self.nursery_2, "Second")
        # the same flock can be completed, and split over two nurseries
        more = self._hatch(self.layer, 300, "H-more")
        self._transfer((more, 100, self.stock, self.nursery_2, first))
        self._transfer((more, 200, self.stock, self.nursery_1, first))
        self.assertEqual((self._birds(self.nursery_2, first), self._birds(self.nursery_1, first)), (1100, 200))

    def test_brooding_nursery_overlap_automatic_lots(self):
        self.company.farm_lot_generation_mode = 'auto'
        self._transfer((self._hatch(self.layer, 100, "H1"), 100, self.stock, self.nursery_2))
        later = self._hatch(self.layer, 100, "H2")
        later.farm_arrival_date = self.today + timedelta(days=1)
        with self.assertRaisesRegex(UserError, "Brooding Nursery 2 cannot take TE2-"):
            self._transfer((later, 100, self.stock, self.nursery_2))

    def test_cage_overlap(self):
        """T3: one flock over two cages is fine, a second flock in one of them is not."""
        first = self._place(self.layer, 200, self.nursery_1, "Flock 1")
        self._transfer((first, 120, self.nursery_1, self.cage_1), (first, 80, self.nursery_1, self.cage_2))
        self.assertEqual((self._birds(self.cage_1, first), self._birds(self.cage_2, first)), (120, 80))
        second = self._place(self.layer, 100, self.nursery_1, "Flock 2")
        with self.assertRaisesRegex(UserError, "Cage B1 cannot take Flock 2"):
            self._transfer((second, 100, self.nursery_1, self.cage_1))
        # rebalancing a flock between its own cages, and an independent flock in a free cage
        self._transfer((first, 20, self.cage_1, self.cage_2))
        self._transfer((second, 100, self.nursery_1, self.cage_3))
        self.assertEqual(self._birds(self.cage_3, second), 100)

    # ------------------------------------------------------------------ every way in
    def test_two_batches_in_one_transfer(self):
        one, two = (self._place(self.layer, 50, house, house.name) for house in (self.nursery_1, self.nursery_2))
        with self.assertRaisesRegex(UserError, "several batches into .*Cage B1"):
            self._transfer((one, 50, self.nursery_1, self.cage_1), (two, 50, self.nursery_2, self.cage_1))
        self._transfer((one, 50, self.nursery_1, self.cage_1), (two, 50, self.nursery_2, self.cage_2))

    def test_receipt_and_inventory_adjustment(self):
        first = self._place_layers_in_cages("Flock 1", self.cage_1)
        other = self._create_flock("Flock 2", self.layer)
        with self.assertRaisesRegex(UserError, "Cage B1 cannot take Flock 2"):
            self._transfer((other, 10, self.supplier, self.cage_1))

        def count(lot, quantity):
            self.env['stock.quant'].with_context(inventory_mode=True).create({
                'product_id': lot.product_id.id, 'location_id': self.cage_1.id, 'lot_id': lot.id,
                'inventory_quantity': quantity}).action_apply_inventory()
        with self.assertRaisesRegex(UserError, "Cage B1 cannot take Flock 2"):
            count(other, 10)
        self.env['stock.quant'].search([('lot_id', '=', first.id), ('location_id', '=', self.cage_1.id)]).with_context(
            inventory_mode=True).write({'inventory_quantity': 105})
        self.env['stock.quant'].search([('lot_id', '=', first.id)]).action_apply_inventory()
        self.assertEqual(self._birds(self.cage_1, first), 105)

    def test_sublocation_belongs_to_the_house(self):
        self._place(self.broiler, 100, self.shed_3, "Batch 1")
        pen = self.env['stock.location'].create({'name': "Pen 1", 'location_id': self.shed_3.id})
        second = self._place(self.broiler, 100, self.shed_4, "Batch 2")
        with self.assertRaisesRegex(UserError, "Broiler Shed 3 cannot take Batch 2"):
            self._transfer((second, 100, self.shed_4, pen))

    def test_chicks_are_not_placed_in_a_cage(self):
        with self.assertRaisesRegex(UserError, "cannot be placed directly in .*Cage B1"):
            self._transfer((self._hatch(self.layer, 100, "H1"), 100, self.stock, self.cage_1))
        with self.assertRaisesRegex(UserError, "cannot be placed directly in .*Cage B1"):
            self._hatch(self.layer, 100, "H2", self.cage_1)

    def test_chicks_only_join_a_brooding_batch(self):
        batch = self._place(self.broiler, 100, self.shed_3, "Batch 1")
        batch.action_start_broiler_growing()
        more = self._hatch(self.broiler, 50, "H-more")
        with self.assertRaisesRegex(UserError, "cannot join Batch 1: it is Growing"):
            self._transfer((more, 50, self.stock, self.shed_3, batch))

    def test_ended_flock_does_not_enter_a_house(self):
        flock = self._place_layers_in_cages("Flock 1", self.cage_1)
        flock.action_mark_spent()
        with self.assertRaisesRegex(UserError, "Flock 1 is Spent / Depleted"):
            self._transfer((flock, 100, self.cage_1, self.cage_2))
        self._transfer((flock, 100, self.cage_1, self.stock))
        self._assertStatus(self.cage_1, 'available')

    # ------------------------------------------------------------------ cleanup before the next batch
    def test_broiler_batch_must_be_closed(self):
        """T4: at 0 birds without Close Batch the shed still waits; Close Batch frees it."""
        first = self._place(self.broiler, 100, self.shed_3, "Batch 1")
        self._assertStatus(self.shed_3, 'occupied', "100 live birds of Batch 1 (Brooding)")
        self.assertEqual(self.shed_3.farm_current_flock_id, first)
        with self.assertRaisesRegex(UserError, "still has 100 live birds"):
            first.action_close_broiler_batch()
        self._transfer((first, 100, self.shed_3, self.customer))
        self._assertStatus(self.shed_3, 'cleanup_required', "Batch 1", "Close Batch")
        with self.assertRaisesRegex(UserError, r"cleanup is required:\n- Broiler batch Batch 1"):
            self._place(self.broiler, 100, self.shed_3, "Batch 2")
        first.action_close_broiler_batch()
        self._assertStatus(self.shed_3, 'available')
        self.assertFalse(self.shed_3.farm_current_flock_id)
        self._place(self.broiler, 100, self.shed_3, "Batch 3")

    def test_batch_alive_in_another_shed_does_not_hold_the_shed_it_left(self):
        batch = self._place(self.broiler, 100, self.shed_3, "Batch 1")
        self._transfer((batch, 100, self.shed_3, self.shed_4))
        self._assertStatus(self.shed_3, 'available')
        self._place(self.broiler, 100, self.shed_3, "Batch 2")

    def test_open_transfer_of_another_batch(self):
        planned = self._create_flock("Planned", self.broiler)
        picking = self._transfer(
            (self._hatch(self.broiler, 100, "H1"), 100, self.stock, self.shed_3, planned), validate=False)
        self._assertStatus(self.shed_3, 'cleanup_required', picking.name, "Planned")
        with self.assertRaisesRegex(UserError, "Transfer .* of Planned is still open"):
            self._place(self.broiler, 100, self.shed_3, "Other")
        # its own chicks, in a second truck, are not held
        self._transfer((self._hatch(self.broiler, 50, "H2"), 50, self.stock, self.shed_3, planned))
        self._validate(picking)
        self.assertEqual(self._birds(self.shed_3, planned), 150)

    def test_open_transfer_automatic_lots(self):
        self.company.farm_lot_generation_mode = 'auto'
        lots = [self._hatch(self.broiler, 100, f"H{index}") for index in range(2)]
        trucks = [self._transfer((lot, 100, self.stock, self.shed_3), validate=False) for lot in lots]
        for truck in trucks:    # same arrival: one batch in two trucks
            self._validate(truck)
        self.assertEqual(len(self.shed_3._get_flock_lots()), 1)
        self.assertEqual(self.shed_3.get_live_bird_count(), 200)

    # ------------------------------------------------------------------ allocation wizard and screens
    def test_allocation_wizard(self):
        self._place_layers_in_cages("Flock 1", self.cage_1)
        second = self._place(self.layer, 100, self.nursery_1, "Flock 2")
        wizard = self.env['farm.cage.allocation.wizard'].with_user(self.manager_user).with_context(
            default_brooding_location_id=self.nursery_1.id).create({})
        wizard.action_split_equally()
        self.assertEqual({line.cage_location_id.name: line.quantity for line in wizard.line_ids},
                         {"Cage B1": 0, "Cage B2": 50, "Cage B3": 50})
        wizard.line_ids.filtered(lambda line: line.cage_location_id == self.cage_1).quantity = 10
        with self.assertRaisesRegex(UserError, "Cage B1 cannot take Flock 2"):
            wizard.action_allocate()
        wizard.line_ids.filtered(lambda line: line.cage_location_id == self.cage_1).quantity = 0
        wizard.action_allocate()
        self.assertEqual(second.flock_stage, 'rearing')
        self.assertEqual(second.flock_location_ids, self.cage_2 | self.cage_3)

    def test_screens(self):
        self._place(self.broiler, 100, self.shed_3, "Batch 1")
        houses = self.env['stock.location'].with_user(self.manager_user).search(
            [('id', 'child_of', self.estate.id)])
        status = {house.name: house.farm_house_status for house in houses}
        self.assertEqual(status, {
            "Test Estate 2": False, "Laying Shed B": False, "Broiler Shed 3": 'occupied', "Broiler Shed 4": 'available',
            "Brooding Nursery 1": 'available', "Brooding Nursery 2": 'available',
            "Cage B1": 'available', "Cage B2": 'available', "Cage B3": 'available'})
        form = Form(self.shed_3.with_user(self.manager_user), 'stock.view_location_form')
        self.assertEqual(form.farm_house_status, 'occupied')
        self.env['stock.location'].new({'farm_hierarchy_level': 'cage'}).farm_house_status  # a house not saved yet

    def test_other_moves_are_untouched(self):
        feed = self.env['product.product'].create({'name': "Feed", 'is_storable': True})
        self._place(self.broiler, 100, self.shed_3, "Batch 1")
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.warehouse.int_type_id.id, 'location_id': self.supplier.id,
            'location_dest_id': self.shed_3.id,
            'move_ids': [Command.create({
                'product_id': feed.id, 'uom_id': feed.uom_id.id, 'product_uom_qty': 5, 'quantity': 5,
                'location_id': self.supplier.id, 'location_dest_id': self.shed_3.id})]})
        picking.action_confirm()
        self._validate(picking)
