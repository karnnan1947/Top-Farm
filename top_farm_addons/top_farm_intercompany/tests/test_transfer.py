from odoo import Command
from odoo.exceptions import UserError, ValidationError
from odoo.tests import Form, tagged

from .common import IntercompanyCommon


@tagged('post_install', '-at_install')
class TestTransfer(IntercompanyCommon):

    # --- Pilot 1: standard transfer ---------------------------------------------
    def test_standard_transfer(self):
        self._buy(self.feed, 2000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self.assertEqual(transfer.state, 'approved')
        self.assertEqual(transfer.line_ids.actual_unit_cost, 100)
        self.assertFalse(self._open(transfer, 'receipt'), "nothing to receive before the dispatch")

        dispatch = self._ship(transfer)
        self.assertEqual(transfer.state, 'in_transit')
        self.assertEqual(self._entry(dispatch.move_ids), {
            self.transit_account: 100000, self._stock_account(self.commercial): -100000})
        self.assertEqual(dispatch.move_ids.account_move_id.company_id, self.commercial)
        self.assertEqual(self._in_transit(), 1000)
        self.assertEqual(self._balance(self.transit_account), 100000, "goods in transit")

        receipt = self._receive(transfer)
        self.assertEqual(transfer.state, 'done')
        self.assertEqual(self._entry(receipt.move_ids), {
            self.transit_account: -100000, self._stock_account(self.farm): 100000})
        self.assertEqual(receipt.move_ids.account_move_id.company_id, self.farm)
        self.assertEqual(receipt.move_ids.move_orig_ids, dispatch.move_ids)

        self.assertEqual(self._in_transit(), 0)
        self.assertEqual(self._balance(self.transit_account), 0)
        self.assertEqual(self._balance(self.transit_account, self.commercial), 100000)
        self.assertEqual(self._balance(self.transit_account, self.farm), -100000)
        self.assertEqual(self._cost(self.wh_farm), 100)
        self.assertEqual((self._on_hand(self.wh_feed), self._on_hand(self.wh_farm)), (1000, 1000))
        self.assertEqual(self._profit(), 0)
        entries = (dispatch | receipt).move_ids.account_move_id
        self.assertFalse(entries.line_ids.tax_ids or entries.line_ids.tax_line_id)
        self.assertEqual(set(entries.mapped('move_type')), {'entry'}, "no invoice nor bill")
        for line in entries.line_ids:
            self.assertIn(transfer.name, line.name)
            self.assertIn("1000", line.name)
        self.assertEqual(transfer.total_internal_margin, 10000)
        self.assertReconciled()

    # --- Pilot 2: the other way round -------------------------------------------
    def test_reverse_flow(self):
        self._buy(self.maize, 500, 80, self.wh_farm)
        self._buy(self.maize, 500, 100, self.wh_trading)
        transfer = self._transfer(500, 85, self.maize, self._create_route(self.wh_farm, self.wh_trading))
        self._ship(transfer)
        self._receive(transfer)
        self.assertEqual(self._cost(self.wh_trading, self.maize), 90)
        self.assertEqual(self._balance(self.transit_account), 0)
        self.assertReconciled()

    # --- Pilot 3: partial dispatch, partial receipt, shortage -------------------
    def test_partial_dispatch_and_receipt(self):
        self._buy(self.feed, 600, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer, 600)
        self.assertEqual(self._open(transfer, 'receipt').move_ids.product_uom_qty, 600)
        self.assertEqual(self._open(transfer, 'dispatch').move_ids.product_uom_qty, 400)

        # The rest leaves later, at another cost, with its own receipt
        self._buy(self.feed, 400, 120, self.wh_feed)
        self._ship(transfer)
        receipts = self._open(transfer, 'receipt').sorted('id')
        self.assertEqual(receipts.move_ids.mapped('product_uom_qty'), [600, 400])
        self.assertEqual([len(move.move_orig_ids) for move in receipts.move_ids], [1, 1])
        self._validate(receipts[0], 250)
        self.assertEqual(transfer.state, 'partial')
        self.assertEqual(transfer.line_ids.qty_in_transit, 750)
        self.assertEqual(self._balance(self.transit_account), 350 * 100 + 400 * 120)
        self._validate(receipts[1])
        self._receive(transfer)
        self.assertEqual(transfer.state, 'done')
        self.assertEqual(self._balance(self.transit_account), 0)
        self.assertEqual(self._cost(self.wh_farm), 108)
        self.assertEqual(transfer.line_ids.actual_unit_cost, 108)
        self.assertReconciled()

    def test_partial_receipts_round_to_zero(self):
        self._buy(self.feed, 3, 33.333333, self.wh_feed)
        transfer = self._transfer(3, 40)
        self._ship(transfer)
        self.assertEqual(self._balance(self.transit_account), 100)
        for _i in range(3):
            self._receive(transfer, 1)
        self.assertEqual(transfer.state, 'done')
        self.assertEqual(self.env.company.currency_id.round(self._balance(self.transit_account)), 0)
        self.assertReconciled()

    def test_over_receipt_blocked(self):
        self._buy(self.feed, 2000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        with self.assertRaisesRegex(ValidationError, "left in transit"):
            self._receive(transfer, 1001)

    def test_over_dispatch_blocked(self):
        self._buy(self.feed, 2000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        with self.assertRaisesRegex(ValidationError, "were approved"):
            self._ship(transfer, 1001)

    def test_dispatch_without_stock_blocked(self):
        self._buy(self.feed, 100, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        with self.assertRaisesRegex(ValidationError, "on hand"):
            self._ship(transfer, 1000)

    def test_unreceived_goods_cannot_be_dropped(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        receipt = self._open(transfer, 'receipt')
        receipt.move_ids.quantity = 980
        with self.assertRaisesRegex(UserError, "stay in transit forever"):
            receipt.with_context(skip_backorder=True, picking_ids_not_to_backorder=receipt.ids).button_validate()
        with self.assertRaisesRegex(UserError, "cannot stay in transit"):
            receipt.action_cancel()
        # Even when the operation type never creates backorders
        receipt.picking_type_id.create_backorder = 'never'
        receipt.button_validate()
        self.assertEqual(self._open(transfer, 'receipt').move_ids.product_uom_qty, 20)
        self.assertEqual(transfer.line_ids.qty_in_transit, 20)

    def test_foreign_product_on_receipt_blocked(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        receipt = self._open(transfer, 'receipt')
        self.env['stock.move'].with_company(self.farm).create({
            'picking_id': receipt.id, 'product_id': self.maize.id, 'product_uom_qty': 5, 'quantity': 5,
            'location_id': receipt.location_id.id, 'location_dest_id': receipt.location_dest_id.id,
            'company_id': self.farm.id})
        with self.assertRaisesRegex(ValidationError, "not on the inter-company transfer"):
            self._validate(receipt)

    def test_shortage_returned_to_source(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        self._receive(transfer, 980)
        # The average cost moves before the goods come back: they return at what they left at
        self._buy(self.feed, 100, 150, self.wh_feed)
        self._wizard(transfer, 'transit', 20)
        self.assertFalse(self._open(transfer, 'receipt'))
        self.assertEqual(transfer.state, 'partial', "still in transit until the source takes them in")
        back = self._validate(self._open(transfer, 'transit_return'))
        self.assertEqual(self._entry(back.move_ids), {
            self.transit_account: -2000, self._stock_account(self.commercial): 2000})
        self.assertEqual(transfer.state, 'done')
        self.assertEqual(self._balance(self.transit_account), 0)
        self.assertEqual(transfer.total_internal_margin, 9800)
        self.assertEqual(self._report(('unit_id', '=', self.unit_feed.id)), 9800)
        self.assertReconciled()

    def test_shortage_written_off(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        for side, company in (('source', self.commercial), ('dest', self.farm)):
            transfer = self._transfer(500, 110)
            self._ship(transfer)
            self._receive(transfer, 490)
            with self.assertRaisesRegex(UserError, "at most"):
                self._wizard(transfer, 'write_off', 11, loss_side=side)
            self._wizard(transfer, 'write_off', 10, loss_side=side)
            self.assertEqual(transfer.state, 'done')
            self.assertEqual(transfer.line_ids.qty_written_off, 10)
            self.assertEqual(self._balance(self.loss_account, company), 1000)
            self.assertEqual(self._balance(self.transit_account), 0)
            self.assertEqual(self._in_transit(), 0)
            self.assertReconciled()
        self.assertEqual(self._profit(), -2000)
        # Feed sold 10 bags it lost itself: margin on 490 at the farm, plus the lost ones at cost
        self.assertEqual(self._report(('unit_id', '=', self.unit_feed.id)), 10000 - 1100)
        self.assertEqual(self._report(('unit_id', '=', self.unit_broiler.id)), -1100)

    def test_full_transit_return_cancels(self):
        self._buy(self.feed, 100, 100, self.wh_feed)
        transfer = self._transfer(100, 110)
        self._ship(transfer)
        self._wizard(transfer, 'transit', 100)
        self._validate(self._open(transfer, 'transit_return'))
        self.assertEqual(transfer.state, 'cancelled')
        self.assertEqual((self._balance(self.transit_account), self._margin()), (0, 0))
        self.assertReconciled()

    # --- Goods revalued while they travel ----------------------------------------
    def test_late_cost_while_in_transit(self):
        """A bill or landed cost changes the dispatch's value after it was posted: transit must still clear."""
        purchase = self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        dispatch = self._ship(transfer)
        self._tick()
        purchase.value_manual = 105000
        purchase._set_value()
        self.assertEqual(dispatch.move_ids.value, -105000, "Odoo revalues the past dispatch, not its entry")
        self._receive(transfer)
        self.assertEqual(self._balance(self.transit_account), 0)
        self.assertEqual(self._cost(self.wh_farm), 100)
        self.assertEqual(transfer.line_ids.actual_unit_cost, 100)
        self.assertReconciled()

    # --- Returns after receipt ------------------------------------------------------
    def _return_received(self, transfer, quantity):
        action = self._wizard(transfer, 'received', quantity)
        back = self.env['ic.stock.transfer'].browse(action['res_id'])
        self.assertEqual(back.state, 'to_approve')
        back.action_approve()
        self._ship(back)
        self._receive(back)
        self.assertEqual(back.state, 'done')
        return back

    def test_return_on_original_basis(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        self._receive(transfer)
        # Both averages drift before the return
        self._buy(self.feed, 1000, 120, self.wh_farm)
        self._buy(self.feed, 1000, 130, self.wh_feed)
        self.assertEqual(self._cost(self.wh_farm), 110)

        back = self._return_received(transfer, 200)
        dispatch = back.picking_ids.filtered(lambda p: p.ic_role == 'dispatch').move_ids
        self.assertEqual(self._entry(dispatch), {
            self.transit_account: 20000, self._stock_account(self.farm): -20000})
        self.assertEqual(self._balance(self.transit_account), 0)
        # 800 at 100 and 1,000 at 120, as if the 200 had never come
        self.assertAlmostEqual(self._cost(self.wh_farm), 200000 / 1800, 4)
        self.assertAlmostEqual(self._cost(self.wh_feed), 150000 / 1200, 4)
        self.assertEqual(transfer.line_ids.qty_returned, 200)
        self.assertEqual(back.line_ids.mgmt_unit_price, 110)
        self.assertEqual(transfer.total_internal_margin + back.total_internal_margin, 8000)
        self.assertEqual(self._report(('unit_id', '=', self.unit_feed.id)), 8000)
        self.assertEqual(self._margin(self.unit_broiler), 8000)
        self.assertReconciled()
        # Later moves keep the corrected average
        self._consume(self.feed, 900, self.wh_farm)
        self.assertAlmostEqual(self._cost(self.wh_farm), 200000 / 1800, 4)
        self._buy(self.feed, 900, 150, self.wh_farm)
        self.assertAlmostEqual(self._cost(self.wh_farm), (100000 + 135000) / 1800, 4)
        self.assertReconciled()

    def test_late_cost_after_a_return(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        self._receive(transfer)
        purchase = self._buy(self.feed, 1000, 120, self.wh_farm)
        self._return_received(transfer, 200)
        self._tick()
        purchase.value_manual = 138000  # the vendor bill comes in higher
        purchase._set_value()
        self.assertAlmostEqual(self._cost(self.wh_farm), 218000 / 1800, 4)
        self.assertEqual(self._balance(self.transit_account), 0)

    def test_receipt_after_a_manual_cost_change(self):
        """With both companies selected, Odoo would weigh the receipt against the stock of both."""
        self._buy(self.feed, 9000, 100, self.wh_feed)
        self._buy(self.feed, 1000, 100, self.wh_farm)
        self._tick()
        self.feed.with_company(self.farm).standard_price = 110
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        self._receive(transfer)
        self.assertAlmostEqual(self._cost(self.wh_farm), 105, 4)

    def test_return_everything_in_parts(self):
        self._buy(self.feed, 3, 33.333333, self.wh_feed)
        transfer = self._transfer(3, 40)
        self._ship(transfer)
        self._receive(transfer)
        for _i in range(3):
            self._return_received(transfer, 1)
        self.assertFalse(transfer.has_returnable)
        self.assertAlmostEqual(self._balance(self.transit_account), 0, 2)
        self.assertAlmostEqual(self._balance(self._stock_account(self.farm), self.farm), 0, 2)
        self.assertAlmostEqual(self._margin(), 0, 2)
        self.assertAlmostEqual(self._report(('segment', '=', '1_unit')), 0, 2)
        self.assertReconciled()

    def test_cannot_return_more_than_received(self):
        self._buy(self.feed, 100, 100, self.wh_feed)
        transfer = self._transfer(100, 110)
        self._ship(transfer)
        self._receive(transfer)
        self._wizard(transfer, 'received', 60)
        self.assertEqual(transfer.line_ids.qty_returnable, 40, "the open return holds its quantity")
        with self.assertRaisesRegex(UserError, "at most"):
            self._wizard(transfer, 'received', 41)

    def test_standard_return_button_blocked(self):
        self._buy(self.feed, 100, 100, self.wh_feed)
        transfer = self._transfer(100, 110)
        dispatch = self._ship(transfer)
        with self.assertRaisesRegex(UserError, "inter-company transfer"):
            dispatch.action_return()

    # --- Lots ---------------------------------------------------------------------
    def test_lot_travels_with_the_goods(self):
        vaccine = self._create_product("Vaccine", tracking='lot')
        lots = self.env['stock.lot'].create([
            {'name': 'VAC-1', 'product_id': vaccine.id}, {'name': 'VAC-2', 'product_id': vaccine.id}])
        lots[1].company_id = self.commercial
        for lot in lots:
            self._buy(vaccine, 50, 10, self.wh_feed, lot=lot)
        transfer = self._transfer(20, 12, vaccine, lot_id=lots[1].id)
        self.assertEqual(self._open(transfer, 'dispatch').move_line_ids.lot_id, lots[1], "requested lot reserved")
        self._ship(transfer)
        self.assertEqual(self._open(transfer, 'receipt').move_line_ids.lot_id, lots[1])
        self._receive(transfer)
        quant = self.env['stock.quant'].search(
            [('product_id', '=', vaccine.id), ('location_id', '=', self.wh_farm.lot_stock_id.id)])
        self.assertEqual((quant.lot_id, quant.quantity), (lots[1], 20))

    # --- Units of measure -----------------------------------------------------------
    def test_price_per_bag(self):
        kg = self.env.ref('uom.product_uom_kgm')
        bag = self.env['uom.uom'].create({'name': "Bag 50 kg", 'relative_factor': 50, 'relative_uom_id': kg.id})
        feed = self._create_product("Feed in bags", uom_id=kg.id)
        self._buy(feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(10, 5500, feed, uom_id=bag.id)
        self.assertEqual(transfer.line_ids.actual_unit_cost, 5000)
        self._ship(transfer)
        self._receive(transfer)
        self.assertEqual(self._on_hand(self.wh_farm, feed), 500)
        self.assertEqual((transfer.total_actual_value, transfer.total_mgmt_value), (50000, 55000))
        self.assertEqual(self._margin(self.unit_broiler), 5000)
        self.assertReconciled()

    # --- From the screen ------------------------------------------------------------
    def test_partial_quantities_from_the_screen(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        dispatch = self._open(transfer, 'dispatch')
        dispatch.move_ids.quantity = 900
        dispatch.move_ids.picked = True
        question = dispatch.button_validate()
        self.assertEqual(question['res_model'], 'stock.backorder.confirmation')
        Form.from_action(self.env, question).save().process_cancel_backorder()
        self.assertEqual(transfer.state, 'in_transit')
        self.assertFalse(self._open(transfer, 'dispatch'), "the source gave up the last 100")

        self._tick()
        receipt = self._open(transfer, 'receipt')
        receipt.move_ids.quantity = 500
        receipt.move_ids.picked = True
        self.assertIs(receipt.button_validate(), True, "a receipt asks nothing: what is missing stays open")
        self.assertEqual(self._open(transfer, 'receipt').move_ids.product_uom_qty, 400)
        self._receive(transfer)
        self.assertEqual(transfer.state, 'done')
        self.assertEqual(self._balance(self.transit_account), 0)

    def test_settings(self):
        self.transit.write({'active': False, 'valuation_account_id': False})
        settings = self.env['res.config.settings'].with_company(self.commercial).create({})
        self.assertFalse(settings.ic_transit_account_id)
        settings.ic_transit_account_id = self.transit_account
        settings.execute()
        self.assertEqual((self.transit.active, self.transit.valuation_account_id), (True, self.transit_account))

    def test_route_form(self):
        with Form(self.env['ic.transfer.route']) as form:
            form.source_company_id = self.farm
            form.source_warehouse_id = self.wh_farm
            form.dest_company_id = self.commercial
            form.dest_warehouse_id = self.wh_trading
        self.assertEqual(form.record.source_location_id, self.wh_farm.lot_stock_id)
        self.assertEqual(form.record.dest_unit_id, self.unit_trading)
        with self.assertRaisesRegex(ValidationError, "two different"):
            self._create_route(self.wh_farm, self.wh_farm)

    # --- Options ------------------------------------------------------------------
    def test_auto_receive(self):
        self.route_feed.auto_receive = True
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        self.assertEqual(transfer.state, 'done')
        self.assertEqual(self._balance(self.transit_account), 0)

    def test_default_prices(self):
        self._buy(self.feed, 100, 100, self.wh_feed)
        self._buy(self.maize, 100, 100, self.wh_feed)
        other = self._create_product("Other", categ_id=self.env['product.category'].create({'name': "Other"}).id)
        self.route_feed.price_rule_ids = [
            Command.create({'applied_on': 'all', 'markup_percent': 0.05}),
            Command.create({'applied_on': 'category', 'categ_id': self.category.id, 'markup_percent': 0.10}),
            Command.create({'applied_on': 'product', 'product_id': self.maize.id, 'method': 'fixed', 'fixed_price': 117}),
        ]
        transfer = self.env['ic.stock.transfer'].create({
            'route_id': self.route_feed.id,
            'line_ids': [Command.create({'product_id': p.id}) for p in (self.feed, self.maize, other)]})
        self.assertEqual([round(price, 2) for price in transfer.line_ids.mapped('mgmt_unit_price')], [110, 117, 0])

    # --- Changing one's mind --------------------------------------------------------
    def test_cancel(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        transfer.action_cancel()
        self.assertEqual((transfer.state, transfer.picking_ids.state), ('cancelled', 'cancel'))
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        with self.assertRaisesRegex(UserError, "already been dispatched"):
            transfer.action_cancel()

    def test_dispatch_rest_abandoned(self):
        self._buy(self.feed, 600, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer, 600)
        self._receive(transfer)
        self.assertEqual(transfer.state, 'partial')
        self._open(transfer, 'dispatch').action_cancel()
        self.assertEqual(transfer.state, 'done')

    def test_done_moves_locked(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        dispatch = self._ship(transfer)
        with self.assertRaisesRegex(UserError, "can no longer be changed"):
            dispatch.move_line_ids.quantity = 900

    def test_configuration_errors(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        self.category.with_company(self.farm).property_valuation = 'periodic'
        transfer = self._transfer(1000, 110, approve=False)
        with self.assertRaisesRegex(ValidationError, "Perpetual"):
            transfer.action_submit()
        self.category.with_company(self.farm).property_valuation = 'real_time'
        self.transit.valuation_account_id = False
        with self.assertRaisesRegex(ValidationError, "Transit account"):
            transfer.action_submit()

    def test_company_of_the_user_does_not_matter(self):
        """Everything is posted in the company of the picking, whatever company is active."""
        self._buy(self.feed, 1000, 100, self.wh_feed)
        self.env = self.env(context={**self.env.context, 'allowed_company_ids': (self.farm | self.commercial).ids})
        transfer = self._transfer(1000, 110, env=self.env)
        dispatch = self._ship(transfer)
        self.assertEqual(dispatch.move_ids.account_move_id.journal_id, self.commercial.account_stock_journal_id)
        self.env = self.env(context={**self.env.context, 'allowed_company_ids': (self.commercial | self.farm).ids})
        receipt = self._receive(transfer.with_env(self.env))
        self.assertEqual(receipt.move_ids.account_move_id.journal_id, self.farm.account_stock_journal_id)


@tagged('post_install', '-at_install')
class TestTransferBranches(TestTransfer):
    """Same scenarios with one company and two branches, the structure recommended in the brief."""
    allow_inherited_tests_method = True

    @classmethod
    def _create_companies(cls):
        parent = cls.env['res.company'].create({'name': "Top Farms Lanka Test"})
        cls.env.user.company_ids |= parent
        cls.env['account.chart.template']._load('generic_coa', parent, install_demo=False)
        branches = cls.env['res.company'].create([
            {'name': "Commercial Branch", 'parent_id': parent.id}, {'name': "BA Branch", 'parent_id': parent.id}])
        return branches[0], branches[1], parent
