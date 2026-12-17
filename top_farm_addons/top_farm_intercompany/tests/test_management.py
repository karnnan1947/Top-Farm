from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import IntercompanyCommon


@tagged('post_install', '-at_install')
class TestManagement(IntercompanyCommon):

    def _row(self, move_type, unit):
        return self.env['ic.mgmt.cost.ledger'].search(
            [('move_type', '=', move_type), ('unit_id', '=', unit.id), ('held_in', '=', 'stock')], limit=1)

    def _post_entry(self, account, amount, company, distribution):
        """An external income (positive) or expense (negative)."""
        bank = self.env['account.account'].search(
            [('account_type', '=', 'asset_current'), ('company_ids', 'in', company.ids),
             ('id', '!=', self.transit_account.id)], limit=1)
        entry = self.env['account.move'].with_company(company).create({
            'move_type': 'entry', 'date': '2027-01-15',
            'journal_id': self.env['account.journal'].search(
                [('company_id', '=', company.id), ('type', '=', 'general')], limit=1).id,
            'line_ids': [
                Command.create({'account_id': account.id, 'balance': -amount, 'analytic_distribution': distribution}),
                Command.create({'account_id': bank.id, 'balance': amount})]})
        entry.action_post()
        return entry

    # --- Pilot 4: the worked example of the plan -----------------------------------
    def test_partial_consumption_and_bridge(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        self.assertEqual(self._margin(held_in='transit'), 10000)
        self.assertReconciled()
        self._receive(transfer)
        self.assertEqual(self._row('transfer_in', self.unit_broiler).running_mgmt_avg_cost, 110)
        self._consume(self.feed, 600, self.wh_farm)

        self.assertEqual(self._profit(), -60000)
        self.assertEqual(self._report(('unit_id', '=', self.unit_feed.id)), 10000)
        self.assertEqual(self._report(('unit_id', '=', self.unit_broiler.id)), -66000)
        self.assertEqual(-self._row('consumption', self.unit_broiler).mgmt_value, 66000)
        self.assertEqual(self._margin(), 4000, "margin of the 400 kg left")
        self.assertEqual(self._report(('segment', '=', '3_elimination')), -4000)
        self.assertReconciled()

        self._consume(self.feed, 400, self.wh_farm)
        self.assertEqual(self._margin(), 0)
        self.assertReconciled()

    def test_external_purchases_dilute_the_margin(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        self._receive(transfer)
        self._buy(self.feed, 1000, 108, self.wh_farm)
        self.assertEqual(self._row('external_in', self.unit_broiler).running_mgmt_avg_cost, 109)
        self._consume(self.feed, 1000, self.wh_farm)
        self.assertEqual(self._report(('unit_id', '=', self.unit_broiler.id)), -109000)
        self.assertReconciled()

    def test_opening_stock_dilutes_the_margin(self):
        self._buy(self.feed, 1000, 100, self.wh_farm)
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        self._receive(transfer)
        self._consume(self.feed, 1000, self.wh_farm)
        self.assertEqual(self._margin(), 5000)
        self.assertReconciled()

    def test_returned_consumption_restores_the_margin(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        self._receive(transfer)
        used = self._consume(self.feed, 600, self.wh_farm)
        self._move(self.feed, 100, self.consumed[self.farm], self.wh_farm.lot_stock_id, self.farm,
                   origin_returned_move_id=used.id)
        self.assertEqual(self._margin(), 5000)
        self.assertEqual(self._report(('unit_id', '=', self.unit_broiler.id)), -55000)
        self.assertReconciled()

    # --- Two units in the same company -------------------------------------------------
    def test_transfer_within_one_company(self):
        self._buy(self.maize, 1000, 50, self.wh_trading)
        transfer = self._transfer(600, 55, self.maize, self.route_trading)
        self.assertEqual(transfer.transfer_type, 'intra_company')
        picking = self._ship(transfer)
        self.assertEqual(transfer.state, 'done')
        self.assertFalse(picking.move_ids.account_move_id, "nothing to post: the stock stays in the company")
        self.assertEqual(transfer.total_internal_margin, 3000)
        self.assertEqual(self._report(('unit_id', '=', self.unit_trading.id)), 3000)
        self.assertEqual(self._margin(self.unit_feed), 3000)
        self.assertEqual(self._row('transfer_in', self.unit_feed).running_mgmt_avg_cost, 55)
        self.assertReconciled()
        # Trading's own stock is not affected by the price it charged
        self._consume(self.maize, 400, self.wh_trading)
        self.assertEqual(self._report(('unit_id', '=', self.unit_trading.id)), 3000 - 20000)
        self.assertReconciled()

        back = self.env['ic.stock.transfer'].browse(self._wizard(transfer, 'received', 100)['res_id'])
        back.action_approve()
        self._ship(back)
        self.assertEqual(back.state, 'done')
        self.assertEqual(self._margin(self.unit_feed), 2500)
        self.assertReconciled()

    def test_two_hops(self):
        """Trading to Feed Mill to Farm: the margins of both hops add up and are both eliminated."""
        self._buy(self.maize, 1000, 50, self.wh_trading)
        self._ship(self._transfer(1000, 55, self.maize, self.route_trading))
        second = self._transfer(1000, 60, self.maize)
        self._ship(second)
        self._receive(second)
        self.assertEqual(self._report(('unit_id', '=', self.unit_trading.id)), 5000)
        self.assertEqual(self._report(('unit_id', '=', self.unit_feed.id)), 5000)
        self.assertEqual(self._margin(), 10000)
        self._consume(self.maize, 250, self.wh_farm)
        self.assertEqual(self._report(('unit_id', '=', self.unit_broiler.id)), -15000)
        self.assertEqual(self._margin(), 7500)
        self.assertReconciled()

    def test_manufacturing_carries_the_margin(self):
        self._buy(self.maize, 1000, 50, self.wh_trading)
        self._ship(self._transfer(1000, 55, self.maize, self.route_trading))
        self._tick()
        production = self.env['mrp.production'].with_company(self.commercial).create({
            'product_id': self.feed.id, 'product_qty': 500, 'picking_type_id': self.wh_feed.manu_type_id.id,
            'company_id': self.commercial.id,
            'location_src_id': self.wh_feed.lot_stock_id.id, 'location_dest_id': self.wh_feed.lot_stock_id.id,
            'move_raw_ids': [Command.create({
                'product_id': self.maize.id, 'product_uom_qty': 600, 'uom_id': self.maize.uom_id.id})]})
        production.action_confirm()
        production.action_assign()
        production.qty_producing = 500
        production.move_raw_ids.quantity = 600
        production.move_raw_ids.picked = True
        production.button_mark_done()
        self.assertEqual(production.state, 'done')

        self.assertEqual(self._margin(held_in='wip'), 0)
        made = self._row('mfg_in', self.unit_feed)
        self.assertEqual((made.product_id, made.margin_delta), (self.feed, 3000))
        self.assertEqual(self._cost(self.wh_feed), 60)
        self.assertEqual(made.running_mgmt_avg_cost, 66)
        self.assertReconciled()
        # 66 is what the feed costs the mill: selling at 70 earns 4, and the farm's stock holds 10 in all
        transfer = self._transfer(500, 70)
        self._ship(transfer)
        self._receive(transfer)
        self.assertEqual(self._report(('unit_id', '=', self.unit_feed.id)), 2000)
        self._consume(self.feed, 200, self.wh_farm)
        self.assertEqual(self._report(('unit_id', '=', self.unit_broiler.id)), -14000)
        self.assertEqual(self._margin(), 300 * 10 + 400 * 5)
        self.assertReconciled()

    def test_plain_move_between_units_keeps_the_margin(self):
        self._buy(self.feed, 1000, 100, self.wh_feed)
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        self._receive(transfer)
        layer = self._create_warehouse(self.farm, "Layer Farm", 'LYF', self.env.ref('top_farm_intercompany.business_unit_layer'))
        self._move(self.feed, 300, self.wh_farm.lot_stock_id, layer.lot_stock_id, self.farm)
        self.assertEqual(self._margin(self.unit_broiler), 7000)
        self.assertEqual(self._margin(layer.ic_unit_id), 3000)
        self.assertReconciled()
        with self.assertRaisesRegex(UserError, "still carries an internal margin"):
            layer.ic_unit_id = self.unit_broiler

    # --- Divisional P&L ------------------------------------------------------------------
    def test_shared_overheads(self):
        income = self.env['account.account'].search(
            [('account_type', '=', 'income'), ('company_ids', 'in', self.account_owner.ids)], limit=1)
        rent = self._create_account('620100', "Rent", 'expense')
        feed, trading = str(self.unit_feed.id), str(self.unit_trading.id)
        self._post_entry(income, 1000, self.commercial, {feed: 100})
        self._post_entry(rent, -300, self.commercial, {feed: 60, trading: 40})
        self._post_entry(rent, -50, self.commercial, {feed: 50})
        self._post_entry(rent, -70, self.commercial, False)
        self.assertEqual(self._report(('unit_id', '=', self.unit_feed.id), ('nature', '=', '1_controllable')), 975)
        self.assertEqual(self._report(('unit_id', '=', self.unit_feed.id), ('nature', '=', '2_allocated')), -180)
        self.assertEqual(self._report(('unit_id', '=', self.unit_trading.id)), -120)
        self.assertEqual(self._report(('segment', '=', '2_unassigned')), -95, "missing classification is visible")
        self.assertReconciled()

    def test_unit_combined_with_another_plan(self):
        plan = self.env['account.analytic.plan'].create({'name': "Flocks"})
        flock = self.env['account.analytic.account'].create({'name': "Flock 1", 'plan_id': plan.id})
        self._post_entry(self.feed_expense, -100, self.farm, {f"{flock.id},{self.unit_broiler.id}": 100})
        self.assertEqual(self._report(('unit_id', '=', self.unit_broiler.id)), -100)
        self.assertReconciled()

    def test_untouched_products_have_no_ledger(self):
        self._buy(self.maize, 100, 50, self.wh_feed)
        self._consume(self.maize, 50, self.wh_feed)
        self.assertFalse(self.env['ic.mgmt.cost.ledger'].search_count([('product_id', '=', self.maize.id)]))
