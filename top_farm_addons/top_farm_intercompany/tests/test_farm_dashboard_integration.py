from collections import Counter

from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests import tagged

from odoo.addons.top_farm_dashboard.models.farm_feed_report import FarmFeedReport
from odoo.addons.top_farm_dashboard.models.farm_flock_investment_report import FarmFlockInvestmentReport
from odoo.addons.top_farm_dashboard.models.farm_profitability_report import FarmProfitabilityReport

from .common import IntercompanyCommon

FEED, PROFIT, INVESTMENT = 'farm.feed.report', 'farm.profitability.report', 'farm.flock.investment.report'


@tagged('post_install', '-at_install')
class TestFarmDashboardIntegration(IntercompanyCommon):
    """Feed made by Commercial at 100 and transferred to the farm at 120, given to real flocks."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Location = cls.env['stock.location'].with_company(cls.farm)
        cls.pool_account = cls._create_account('119700', "Broiler Rearing Costs", 'asset_current')

        def location(name, parent=None, **vals):
            return Location.create({'name': name, 'company_id': cls.farm.id, 'location_id': parent and parent.id, **vals})

        # top_farm_core creates it for the first company of the database only, which the test farm is not
        conversion = cls.env.ref('top_farm_core.location_flock_lot_conversion')
        cls.env.cr.execute("UPDATE stock_location SET company_id = NULL WHERE id = %s", [conversion.id])
        conversion.invalidate_recordset(['company_id'])

        cls.store = cls.wh_farm.lot_stock_id
        cls.farm.write({
            'farm_feed_consumption_location_id': location(
                "Feed Expense", usage='inventory', valuation_account_id=cls.feed_expense.id).id,
            'farm_medication_consumption_location_id': location(
                "Medication Expense", usage='inventory', valuation_account_id=cls.feed_expense.id).id,
            'farm_broiler_cost_location_id': location(
                "Broiler Cost Pool", usage='inventory', valuation_account_id=cls.pool_account.id).id,
        })
        cls.estate = location("Test Estate", cls.store, farm_hierarchy_level='farm', farm_code='TST')
        cls.brooding = location("Brooding", cls.estate, farm_hierarchy_level='brooding')
        cls.shed = location("Broiler Shed", cls.estate, farm_hierarchy_level='broiler_shed')
        egg_store = location("Egg Store", cls.store)
        cages = cls.env['account.analytic.account'].create([
            {'name': name, 'plan_id': cls.env.ref('top_farm_core.analytic_plan_farm_cages').id,
             'company_id': cls.farm.id} for name in ("Cage 1", "Cage 2")])
        cls.cage_1, cls.cage_2 = (
            location(account.name, cls.estate, farm_hierarchy_level='cage', farm_analytic_account_id=account.id,
                     farm_egg_location_id=egg_store.id) for account in cages)

        cls.feed.farm_input_type = 'feed'
        cls.booster = cls._create_product("Booster Feed", farm_input_type='feed')
        cls.vaccine = cls._create_product("Vaccine", farm_input_type='medication')
        bird = {'is_farm_bird': True, 'tracking': 'lot', 'lot_valuated': True}
        cls.pullet = cls._create_product("Layer Chick", farm_flock_type='layer', **bird)
        cls.broiler = cls._create_product("Broiler Chick", farm_flock_type='broiler', **bird)
        cls.farm.farm_egg_large_product_id = cls._create_product("Large Egg")
        cls.farm.farm_egg_medium_product_id = cls._create_product("Medium Egg")

    # --- Farm operations ---------------------------------------------------------
    def _place(self, product, birds, house):
        """Day-old chicks received in a house at 50 each: returns their flock lot."""
        hatchery = self.env['stock.lot'].create(
            {'name': f"HATCH-{product.id}", 'product_id': product.id, 'company_id': self.farm.id})
        self._move(product, birds, self.suppliers, house, self.farm, value=birds * 50, lot=hatchery)
        flock = self.env['stock.lot'].search([('farm_source_lot_id', '=', hatchery.id)])
        self.assertEqual((len(flock), flock.initial_bird_count), (1, birds))
        return flock

    def _place_layers(self, birds=100, cages=False):
        flock = self._place(self.pullet, birds, self.brooding)
        if cages:
            self._move(self.pullet, birds, self.brooding, self.cage_1, self.farm, lot=flock)
            flock.action_move_to_rearing()
        return flock

    def _give(self, flock, house, *lines):
        """Confirm a feed log: lines are (product, quantity)."""
        self._tick()
        log = self.env['farm.feed.log'].with_company(self.farm).create({
            'company_id': self.farm.id, 'location_id': house.id, 'flock_lot_id': flock.id, 'date': '2027-01-15',
            'line_ids': [Command.create({
                'product_id': product.id, 'source_location_id': self.store.id, 'quantity': quantity,
            }) for product, quantity in lines]})
        log.action_confirm()
        return log

    def _send(self, quantity, price, product=None, cost=100):
        """Commercial buys the product and transfers it to the farm."""
        self._buy(product or self.feed, quantity, cost, self.wh_feed)
        transfer = self._transfer(quantity, price, product)
        self._ship(transfer)
        self._receive(transfer)
        return transfer

    # --- Reports -----------------------------------------------------------------
    def _rows(self, model, flock, *domain, env=None):
        self.env.flush_all()
        self.env.invalidate_all()
        return (env or self.env)[model].search([('flock_lot_id', '=', flock.id), *domain])

    def _totals(self, model, flock, *fnames, domain=()):
        self.env.flush_all()
        [values] = self.env[model]._read_group(
            [('flock_lot_id', '=', flock.id), *domain], [], [f'{fname}:sum' for fname in fnames])
        return [round(value, 4) for value in values]

    # --- The three reports ---------------------------------------------------------
    def test_transferred_feed(self):
        self._send(1000, 120)
        flock = self._place_layers()
        self._give(flock, self.brooding, (self.feed, 300))

        row = self._rows(FEED, flock)
        self.assertRecordValues(row, [{
            'quantity': 300, 'cost': 30000, 'cost_per_unit': 100,
            'ic_transfer_cost': 36000, 'ic_transfer_margin': 6000, 'ic_transfer_cost_per_unit': 120}])

        row = self._rows(PROFIT, flock)
        self.assertRecordValues(row, [{
            'feed_cost': 30000, 'total_cost': 30000, 'gross_profit': -30000,
            'ic_feed_cost': 36000, 'ic_medication_cost': 0, 'ic_transfer_margin': 6000, 'ic_total_cost': 36000,
            'ic_gross_profit': -36000}])

        feed, chicks = (self._rows(INVESTMENT, flock, ('component', '=', name)) for name in ('feed', 'chick'))
        self.assertRecordValues(feed, [{
            'cost': 30000, 'ic_transfer_cost': 36000, 'ic_transfer_margin': 6000,
            'cost_per_bird': 300, 'ic_cost_per_bird': 360, 'ic_cost_per_placed_bird': 360}])
        self.assertRecordValues(chicks, [{
            'cost': 5000, 'ic_transfer_cost': 5000, 'ic_transfer_margin': 0, 'ic_cost_per_placed_bird': 50}])
        self.assertEqual(self._totals(INVESTMENT, flock, 'cost', 'ic_transfer_cost', 'ic_cost_per_bird'),
                         [35000, 41000, 410])
        # The books only know the actual cost
        self.assertEqual(self._balance(self.feed_expense, self.farm), 30000)

    def test_bought_feed_has_no_margin(self):
        self._buy(self.feed, 1000, 108, self.wh_farm)
        flock = self._place_layers()
        self._give(flock, self.brooding, (self.feed, 300))
        for model, cost in ((FEED, 'cost'), (PROFIT, 'total_cost'), (INVESTMENT, 'cost')):
            for row in self._rows(model, flock):
                transfer_cost = row['ic_total_cost' if model == PROFIT else 'ic_transfer_cost']
                self.assertEqual((row.ic_transfer_margin, transfer_cost), (0, row[cost]))

    def test_mixed_stock_is_averaged(self):
        self._send(1000, 120)
        self._buy(self.feed, 1000, 110, self.wh_farm)   # average 105, 10 of margin per kg
        flock = self._place_layers()
        self._give(flock, self.brooding, (self.feed, 400))
        self.assertEqual(
            self._totals(FEED, flock, 'cost', 'ic_transfer_cost', 'ic_transfer_cost_per_unit'), [42000, 46000, 115])
        self.assertEqual(self._totals(PROFIT, flock, 'feed_cost', 'ic_feed_cost'), [42000, 46000])
        self.assertEqual(
            self._totals(INVESTMENT, flock, 'cost', 'ic_transfer_cost', domain=[('component', '=', 'feed')]),
            [42000, 46000])

    def test_each_row_gets_its_own_margin(self):
        """Transferred and bought products given on the same day to the same flock, in the same house."""
        self._send(1000, 120)
        self._send(100, 8, self.vaccine, cost=5)
        self._buy(self.booster, 1000, 90, self.wh_farm)
        flock = self._place_layers()
        self._give(flock, self.brooding, (self.feed, 200), (self.booster, 100), (self.vaccine, 50))
        self._give(flock, self.brooding, (self.feed, 200))   # same as the first line in every column
        self.assertCountEqual(
            [(row.feed_cost, row.ic_feed_cost, row.medication_cost, row.ic_medication_cost)
             for row in self._rows(PROFIT, flock)],
            [(20000, 24000, 0, 0), (20000, 24000, 0, 0), (9000, 9000, 0, 0), (0, 0, 250, 400)])
        self.assertCountEqual(
            [(row.product_id, row.cost, row.ic_transfer_cost)
             for row in self._rows(INVESTMENT, flock, ('component', '!=', 'chick'))],
            [(self.feed, 20000, 24000), (self.feed, 20000, 24000), (self.booster, 9000, 9000), (self.vaccine, 250, 400)])
        self.assertEqual(self._totals(FEED, flock, 'ic_transfer_margin'), [8150])
        self.assertEqual(self._totals(PROFIT, flock, 'ic_transfer_margin'), [8150])

    def test_laying_feed_in_egg_production(self):
        self._send(1000, 120)
        flock = self._place_layers(cages=True)
        self._give(flock, self.cage_1, (self.feed, 100))
        flock.action_start_laying_phase()
        log = self._give(flock, self.cage_1, (self.feed, 50))
        self.assertEqual(log.state, 'confirmed')
        self._tick()
        eggs = self.env['farm.egg.collection'].with_company(self.farm).create({
            'company_id': self.farm.id, 'cage_location_id': self.cage_1.id, 'flock_lot_id': flock.id,
            'date': '2027-01-15', 'qty_large': 60, 'qty_medium': 20})
        eggs.action_generate_split_manufacturing_orders()

        rows = self._rows(FEED, flock, ('consumption', '=', 'egg_mo'))
        self.assertEqual(len(rows), 2, "one production order per grade")
        self.assertEqual((sum(rows.mapped('cost')), sum(rows.mapped('ic_transfer_cost'))), (5000, 6000))
        self.assertEqual(self._totals(PROFIT, flock, 'feed_cost', 'ic_feed_cost', 'ic_transfer_margin'),
                         [15000, 18000, 3000])
        self.assertEqual(
            self._totals(INVESTMENT, flock, 'cost', 'ic_transfer_cost', domain=[('component', '=', 'feed')]),
            [10000, 12000], "laying feed is not part of the investment")

    def test_broiler_batch(self):
        self._send(1000, 120)
        batch = self._place(self.broiler, 100, self.shed)
        batch.broiler_avg_weight = 2
        self._give(batch, self.shed, (self.feed, 300))
        self.assertRecordValues(self._rows(FEED, batch), [{
            'consumption': 'capitalized', 'cost': 30000, 'ic_transfer_cost': 36000}])
        self.assertEqual(self._totals(PROFIT, batch, 'feed_cost', 'ic_feed_cost', 'ic_gross_profit'),
                         [30000, 36000, -36000])
        self.assertEqual(
            self._totals(INVESTMENT, batch, 'cost', 'ic_transfer_cost', 'cost_per_kg', 'ic_cost_per_kg'),
            [35000, 41000, 175, 205])

    def test_margin_follows_the_cost_split(self):
        """Accounting shares the feed cost between two cages, or charges only a part of it to the flock."""
        self._send(1000, 120)
        flock = self._place_layers(cages=True)
        log = self._give(flock, self.cage_1, (self.feed, 100))
        line = log.picking_ids.move_ids.account_move_id.line_ids.filtered('farm_stock_move_id')
        keys = {cage: f"{flock.flock_analytic_account_id.id},{cage.farm_analytic_account_id.id}"
                for cage in (self.cage_1, self.cage_2)}
        line.analytic_distribution = {keys[self.cage_1]: 60, keys[self.cage_2]: 40}
        self.assertCountEqual(
            [(row.cage_location_id, row.feed_cost, row.ic_feed_cost) for row in self._rows(PROFIT, flock)],
            [(self.cage_1, 6000, 7200), (self.cage_2, 4000, 4800)])
        line.analytic_distribution = {keys[self.cage_1]: 50}
        self.assertEqual(self._totals(PROFIT, flock, 'feed_cost', 'ic_feed_cost'), [5000, 6000])

    # --- Groups ------------------------------------------------------------------------
    def test_ratios_of_a_group(self):
        self._send(1000, 120)
        self._buy(self.booster, 1000, 60, self.wh_farm)
        flock = self._place_layers()
        batch = self._place(self.broiler, 100, self.shed)
        self._give(flock, self.brooding, (self.feed, 100), (self.booster, 300))
        self._give(batch, self.shed, (self.feed, 100))
        self.assertEqual(self._totals(FEED, flock, 'cost_per_unit', 'ic_transfer_cost_per_unit'), [70, 75])
        [(per_bird,)] = self.env[INVESTMENT]._read_group(
            [('flock_lot_id', 'in', (flock | batch).ids)], [], ['ic_cost_per_bird:sum'])
        self.assertFalse(per_bird, "a cost per bird has no meaning over two flocks")

    # --- The original reports ------------------------------------------------------------
    def test_original_columns_are_unchanged(self):
        self._send(1000, 120)
        self._buy(self.booster, 1000, 60, self.wh_farm)
        flock = self._place_layers()
        self._give(flock, self.brooding, (self.feed, 100), (self.booster, 300))
        self._give(flock, self.brooding, (self.feed, 100))
        for model, original in (
                (FEED, FarmFeedReport), (PROFIT, FarmProfitabilityReport), (INVESTMENT, FarmFlockInvestmentReport)):
            report = self.env[model]
            self.env.flush_all()
            names = [name for name, field in report._fields.items()
                     if field.store and name != 'id' and not name.startswith('ic_')]

            def read(names=names, table=report._table):
                self.env.cr.execute(f"SELECT {', '.join(names)} FROM {table}")
                return Counter(self.env.cr.fetchall())

            extended = read()
            original.init(report)
            self.assertEqual(extended, read(), model)
            self.assertTrue(extended)
            report.init()

    def test_rebuilt_with_the_analytic_plans(self):
        self._send(1000, 120)
        flock = self._place_layers()
        self._give(flock, self.brooding, (self.feed, 100))
        plan = self.env['account.analytic.plan'].create({'name': "Another Plan"})
        self.assertEqual(self._totals(PROFIT, flock, 'ic_feed_cost'), [12000])
        plan.unlink()
        self.assertEqual(self._totals(PROFIT, flock, 'ic_feed_cost'), [12000])
        self.assertEqual(self._totals(INVESTMENT, flock, 'ic_transfer_cost'), [17000])

    # --- Users ---------------------------------------------------------------------------
    def test_farm_manager_reads_the_columns(self):
        self._send(1000, 120)
        flock = self._place_layers()
        self._give(flock, self.brooding, (self.feed, 100))
        for login, group in (('estate_manager', 'top_farm_core.group_farm_manager'),
                             ('accountant', 'account.group_account_invoice')):
            user = self._user(login, self.farm, f'base.group_user,{group}')
            env = self.env(user=user, context={'allowed_company_ids': self.farm.ids})
            for model, expected in ((FEED, 2000), (PROFIT, 2000), (INVESTMENT, 2000)):
                self.assertEqual(sum(self._rows(model, flock, env=env).mapped('ic_transfer_margin')), expected)
            with self.assertRaises(AccessError):
                env['ic.mgmt.cost.ledger'].search([])
            for model, view, fname in (
                    (FEED, 'farm_feed_report', 'ic_transfer_cost'), (PROFIT, 'farm_profitability', 'ic_gross_profit'),
                    (INVESTMENT, 'farm_flock_investment', 'ic_cost_per_bird'),
                    (INVESTMENT, 'farm_broiler_investment', 'ic_cost_per_kg')):
                for view_type in ('pivot', 'list'):
                    view_id = self.env.ref(f'top_farm_dashboard.view_{view}_{view_type}').id
                    self.assertIn(fname, env[model].get_view(view_id, view_type)['arch'])

    def test_ledger_has_no_screen(self):
        self.assertFalse(self.env['ir.actions.act_window'].search([('res_model', '=', 'ic.mgmt.cost.ledger')]))
        self.assertFalse(self.env['ir.ui.view'].search([('model', '=', 'ic.mgmt.cost.ledger')]))
        menus = self.env['ir.ui.menu'].search([('parent_id', '=', self.env.ref('top_farm_intercompany.menu_ic_reports').id)])
        self.assertCountEqual(menus.mapped('name'), ["Divisional Management P&L", "Transfer Analysis"])

    def test_row_ids_stable_across_filtered_search_and_read(self):
        """Filtered search() + read() must return the exact flock queried even with multiple flocks."""
        self._send(1000, 120)
        self._buy(self.booster, 1000, 60, self.wh_farm)
        flock_a = self._place_layers()
        flock_b = self._place(self.broiler, 100, self.shed)
        self._give(flock_a, self.brooding, (self.feed, 100), (self.booster, 50))
        self._give(flock_b, self.shed, (self.feed, 200))
        for model in (PROFIT, INVESTMENT):
            for flock in (flock_a, flock_b):
                rows = self._rows(model, flock)
                self.assertTrue(rows)
                self.assertEqual(rows.flock_lot_id, flock)
