from odoo import Command, fields
from odoo.tests import TransactionCase, new_test_user


class FarmCommon(TransactionCase):
    """One estate with two brooding nurseries, three cages and two broiler sheds; birds move through validated
    pickings, as the users do."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.company.farm_lot_generation_mode = 'manual'
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.company.id)], limit=1)
        cls.stock = cls.warehouse.lot_stock_id
        cls.supplier = cls.env.ref('stock.stock_location_suppliers')
        cls.customer = cls.env.ref('stock.stock_location_customers')
        cls.estate = cls._create_house("Test Estate 2", cls.warehouse.view_location_id, 'farm', farm_code='TE2')
        cls.nursery_1 = cls._create_house("Brooding Nursery 1", cls.estate, 'brooding')
        cls.nursery_2 = cls._create_house("Brooding Nursery 2", cls.estate, 'brooding')
        cls.laying_shed = cls._create_house("Laying Shed B", cls.estate, 'shed')
        cls.cage_1, cls.cage_2, cls.cage_3 = (
            cls._create_house(name, cls.laying_shed, 'cage') for name in ("Cage B1", "Cage B2", "Cage B3"))
        cls.shed_3 = cls._create_house("Broiler Shed 3", cls.estate, 'broiler_shed')
        cls.shed_4 = cls._create_house("Broiler Shed 4", cls.estate, 'broiler_shed')
        bird = {'is_storable': True, 'is_farm_bird': True, 'tracking': 'lot', 'lot_valuated': True,
                'standard_price': 100.0}
        cls.layer = cls.env['product.product'].create({'name': "Layer Chick", 'farm_flock_type': 'layer', **bird})
        cls.broiler = cls.env['product.product'].create({'name': "Broiler Chick", 'farm_flock_type': 'broiler', **bird})
        cls.admin_user = new_test_user(
            cls.env, 'farm_admin', groups='base.group_user,base.group_system,top_farm_core.group_farm_manager')
        cls.manager_user = new_test_user(
            cls.env, 'farm_manager', groups='base.group_user,top_farm_core.group_farm_manager')

    # ------------------------------------------------------------------ helpers
    @classmethod
    def _create_house(cls, name, parent, level, **values):
        return cls.env['stock.location'].create({
            'name': name, 'location_id': parent.id, 'usage': 'internal', 'farm_hierarchy_level': level, **values})

    @classmethod
    def _create_flock(cls, name, product):
        return cls.env['stock.lot'].create({'name': name, 'product_id': product.id, 'is_flock_batch': True,
                                            'company_id': cls.company.id})

    @classmethod
    def _transfer(cls, *lines, validate=True):
        """One picking of (lot, quantity, source, destination[, flock lot entered by the clerk]) lines."""
        picking = cls.env['stock.picking'].create({
            'picking_type_id': cls.warehouse.int_type_id.id,
            'location_id': lines[0][2].id, 'location_dest_id': lines[0][3].id,
            'move_ids': [Command.create({
                'product_id': lot.product_id.id, 'uom_id': lot.product_id.uom_id.id, 'product_uom_qty': quantity,
                'location_id': source.id, 'location_dest_id': destination.id,
                'farm_flock_lot_id': flock[0].id if flock else False,
            }) for lot, quantity, source, destination, *flock in lines],
        })
        picking.action_confirm()
        for move, (lot, quantity, source, destination, *__) in zip(picking.move_ids, lines):
            move.move_line_ids.unlink()
            cls.env['stock.move.line'].create({
                'move_id': move.id, 'picking_id': picking.id, 'product_id': lot.product_id.id, 'lot_id': lot.id,
                'quantity': quantity, 'location_id': source.id, 'location_dest_id': destination.id})
        if validate:
            cls._validate(picking)
        return picking

    @classmethod
    def _validate(cls, picking):
        # like the Validate button: nothing is marked as picked by hand
        picking.with_context(skip_backorder=True, skip_sms=True).button_validate()
        assert picking.state == 'done', picking.state

    @classmethod
    def _hatch(cls, product, quantity, name, destination=None):
        """Receive chicks under their hatchery lot."""
        lot = cls.env['stock.lot'].create({'name': name, 'product_id': product.id, 'company_id': cls.company.id})
        cls._transfer((lot, quantity, cls.supplier, destination or cls.stock))
        return lot

    @classmethod
    def _place(cls, product, quantity, house, name):
        """Dispatch new chicks to `house` under the flock lot `name`."""
        flock = cls._create_flock(name, product)
        cls._transfer((cls._hatch(product, quantity, f"HATCH-{name}"), quantity, cls.stock, house, flock))
        return flock

    @classmethod
    def _place_layers_in_cages(cls, name, *cages, birds=100):
        """A flock reared in Nursery 1, then split equally over the cages, in Laying."""
        flock = cls._place(cls.layer, birds * len(cages), cls.nursery_1, name)
        cls._transfer(*((flock, birds, cls.nursery_1, cage) for cage in cages))
        flock._advance_to_rearing()
        flock._start_laying_phase()
        return flock

    def _birds(self, house, flock):
        return house.get_live_bird_count(flock)

    def _assertStatus(self, house, status, *words):
        house.invalidate_recordset()
        self.assertEqual(house.farm_house_status, status, house.farm_house_block_reason)
        for word in words:
            self.assertIn(word, house.farm_house_block_reason)

    @property
    def today(self):
        return fields.Date.context_today(self.env.user)
