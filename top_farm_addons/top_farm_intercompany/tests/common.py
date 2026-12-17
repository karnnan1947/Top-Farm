from datetime import timedelta

from freezegun import freeze_time

from odoo import Command
from odoo.tests import TransactionCase, new_test_user


class IntercompanyCommon(TransactionCase):
    """Commercial (Trading + Feed Manufacturing) and Biological Assets (Broiler), as in the pilot."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context={**cls.env.context, 'tracking_disable': False, 'mail_notrack': True})
        cls.commercial, cls.farm, cls.account_owner = cls._create_companies()
        cls.companies = cls.commercial | cls.farm
        cls.env.user.company_ids |= cls.companies | cls.account_owner
        cls.env.user.group_ids |= (
            cls.env.ref('top_farm_intercompany.group_ic_approver') | cls.env.ref('top_farm_intercompany.group_ic_management')
            | cls.env.ref('account.group_account_manager') | cls.env.ref('stock.group_stock_manager'))
        cls.env = cls.env(context={**cls.env.context, 'allowed_company_ids': (cls.companies | cls.account_owner).ids})

        # Accounts
        cls.transit_account = cls._create_account('119500', "Inter-Company Stock Transit", 'asset_current')
        cls.loss_account = cls._create_account('520900', "Inter-Company Transit Loss", 'expense')
        cls.feed_expense = cls._create_account('510500', "Feed Expense", 'expense_direct_cost')
        cls.transit = cls.env.ref('stock.stock_location_inter_company')
        cls.transit.write({'active': True, 'valuation_account_id': cls.transit_account.id})
        cls.companies.ic_transit_loss_account_id = cls.loss_account

        # Business units and warehouses
        cls.unit_trading = cls.env.ref('top_farm_intercompany.business_unit_trading')
        cls.unit_feed = cls.env.ref('top_farm_intercompany.business_unit_feed')
        cls.unit_broiler = cls.env.ref('top_farm_intercompany.business_unit_broiler')
        cls.wh_trading = cls._create_warehouse(cls.commercial, "Trading", 'TRD', cls.unit_trading)
        cls.wh_feed = cls._create_warehouse(cls.commercial, "Feed Mill", 'FML', cls.unit_feed)
        cls.wh_farm = cls._create_warehouse(cls.farm, "Broiler Farm", 'BRF', cls.unit_broiler)
        cls.suppliers = cls.env.ref('stock.stock_location_suppliers')
        cls.customers = cls.env.ref('stock.stock_location_customers')
        cls.consumed = {
            company: cls.env['stock.location'].create({
                'name': "Feed Consumption", 'usage': 'production', 'company_id': company.id,
                'valuation_account_id': cls.feed_expense.id,
            }) for company in cls.companies}

        # Products
        cls.category = cls.env['product.category'].create({'name': "Poultry Feed"})
        for company in cls.companies:
            cls.category.with_company(company).write(
                {'property_cost_method': 'average', 'property_valuation': 'real_time'})
        cls.feed = cls._create_product("Broiler Starter Feed")
        cls.maize = cls._create_product("Maize")

        # Routes
        cls.route_feed = cls._create_route(cls.wh_feed, cls.wh_farm)
        cls.route_trading = cls._create_route(cls.wh_trading, cls.wh_feed)

    def setUp(self):
        super().setUp()
        # One minute between operations: Odoo orders valued moves by date, to the second
        freezer = freeze_time('2027-01-15 08:00:00')
        self.clock = freezer.start()
        self.addCleanup(freezer.stop)

    # --- Master data -----------------------------------------------------------
    @classmethod
    def _create_companies(cls):
        """Returns (commercial, farm, company owning the shared accounts)"""
        companies = cls.env['res.company'].create([{'name': "Commercial Test"}, {'name': "Biological Assets Test"}])
        cls.env.user.company_ids |= companies
        for company in companies:
            cls.env['account.chart.template']._load('generic_coa', company, install_demo=False)
        return companies[0], companies[1], companies

    @classmethod
    def _create_account(cls, code, name, account_type):
        owners = cls.account_owner
        account = cls.env['account.account'].with_company(owners[0]).create({
            'code': code, 'name': name, 'account_type': account_type, 'company_ids': [Command.set(owners[0].ids)]})
        for owner in owners[1:]:
            account.company_ids |= owner
            account.with_company(owner).code = code
        return account

    @classmethod
    def _create_warehouse(cls, company, name, code, unit):
        return cls.env['stock.warehouse'].create(
            {'name': name, 'code': code, 'company_id': company.id, 'ic_unit_id': unit.id})

    @classmethod
    def _create_product(cls, name, **vals):
        return cls.env['product.product'].create(
            {'name': name, 'is_storable': True, 'categ_id': cls.category.id, 'company_id': False, **vals})

    @classmethod
    def _create_route(cls, source, dest, **vals):
        return cls.env['ic.transfer.route'].create({
            'source_company_id': source.company_id.id, 'source_warehouse_id': source.id,
            'dest_company_id': dest.company_id.id, 'dest_warehouse_id': dest.id, **vals})

    # --- Operations ------------------------------------------------------------
    def _tick(self):
        self.clock.tick(timedelta(minutes=1))

    def _move(self, product, quantity, source, dest, company, value=None, lot=None, **vals):
        self._tick()
        move = self.env['stock.move'].with_company(company).create({
            'product_id': product.id, 'product_uom_qty': quantity, 'uom_id': product.uom_id.id,
            'location_id': source.id, 'location_dest_id': dest.id, 'company_id': company.id, 'reference': "Test move",
            **({'value_manual': value} if value is not None else {}), **vals})
        move._action_confirm()
        if lot:
            move.move_line_ids = [Command.clear(), Command.create({
                'product_id': product.id, 'lot_id': lot.id, 'quantity': quantity,
                'location_id': source.id, 'location_dest_id': dest.id})]
        else:
            move._action_assign()
            move.quantity = quantity
        move.picked = True
        move._action_done()
        return move

    def _buy(self, product, quantity, cost, warehouse, lot=None):
        return self._move(product, quantity, self.suppliers, warehouse.lot_stock_id, warehouse.company_id,
                          value=quantity * cost, lot=lot)

    def _consume(self, product, quantity, warehouse):
        return self._move(product, quantity, warehouse.lot_stock_id, self.consumed[warehouse.company_id],
                          warehouse.company_id)

    def _transfer(self, quantity, price, product=None, route=None, approve=True, env=None, **line_vals):
        self._tick()
        transfer = (env or self.env)['ic.stock.transfer'].create({
            'route_id': (route or self.route_feed).id,
            'line_ids': [Command.create({
                'product_id': (product or self.feed).id, 'qty_requested': quantity, 'mgmt_unit_price': price,
                **line_vals})],
        })
        if approve:
            transfer.action_submit()
            transfer.action_approve()
        return transfer

    def _validate(self, picking, quantity=None):
        """Validate like the button does; a quantity below the demand leaves a backorder."""
        self._tick()
        picking.ensure_one()
        if quantity is None:
            picking.action_assign()
        else:
            picking.move_ids.quantity = quantity
        picking.move_ids.picked = True
        picking.with_context(skip_backorder=True).button_validate()
        self.assertEqual(picking.state, 'done')
        return picking

    def _open(self, transfer, role):
        return transfer.picking_ids.filtered(lambda p: p.ic_role == role and p.state not in ('done', 'cancel'))

    def _ship(self, transfer, quantity=None):
        return self._validate(self._open(transfer, 'dispatch') or self._open(transfer, 'internal'), quantity)

    def _receive(self, transfer, quantity=None):
        return self._validate(self._open(transfer, 'receipt'), quantity)

    def _wizard(self, transfer, mode, quantity, **vals):
        self._tick()
        action = {'received': transfer.action_return_received, 'transit': transfer.action_return_transit,
                  'write_off': transfer.action_write_off}[mode]()
        wizard = self.env['ic.return.wizard'].browse(action['res_id'])
        wizard.write({'reason': "Test", **vals})
        wizard.line_ids.quantity = quantity
        return wizard.action_confirm()

    # --- Checks ----------------------------------------------------------------
    def _balance(self, account, company=None):
        companies = company or self.companies
        lines = self.env['account.move.line'].search([
            ('account_id', '=', account.id), ('company_id', 'in', companies.ids), ('parent_state', '=', 'posted')])
        return sum(lines.mapped('balance'))

    def _profit(self, company=None):
        companies = company or self.companies
        lines = self.env['account.move.line'].search([
            ('account_id.internal_group', 'in', ('income', 'expense')), ('company_id', 'in', companies.ids),
            ('parent_state', '=', 'posted')])
        return -sum(lines.mapped('balance'))

    def _entry(self, move):
        """{account: balance} of the journal entry of a stock move"""
        entry = {}
        for line in move.account_move_id.line_ids:
            entry[line.account_id] = entry.get(line.account_id, 0) + line.balance
        return entry

    def _stock_account(self, company):
        return self.feed.with_company(company)._get_product_accounts()['stock_valuation']

    def _cost(self, warehouse, product=None):
        return (product or self.feed).with_company(warehouse.company_id).standard_price

    def _on_hand(self, warehouse, product=None):
        return self.env['stock.quant']._get_available_quantity(product or self.feed, warehouse.lot_stock_id)

    def _in_transit(self, product=None):
        quants = self.env['stock.quant'].search(
            [('location_id', '=', self.transit.id), ('product_id', '=', (product or self.feed).id)])
        return sum(quants.mapped('quantity'))

    def _margin(self, unit=None, held_in=None):
        domain = [('company_id', 'in', self.companies.ids)]
        if unit:
            domain.append(('unit_id', '=', unit.id))
        if held_in:
            domain.append(('held_in', '=', held_in))
        return sum(self.env['ic.mgmt.cost.ledger'].search(domain).mapped('margin_delta'))

    def _report(self, *domain):
        self.env.flush_all()
        self.env['ic.mgmt.pnl.report'].invalidate_model()
        rows = self.env['ic.mgmt.pnl.report'].search([('company_id', 'in', self.companies.ids), *domain])
        return sum(rows.mapped('amount'))

    def assertReconciled(self):
        """The elimination bridge: combined management profit, less the margin still in stock, is the statutory one."""
        management = self._report(('segment', '!=', '3_elimination'))
        self.assertAlmostEqual(management - self._margin(), self._profit(), 2)
        self.assertAlmostEqual(self._report(), self._profit(), 2)

    def _user(self, login, company, groups):
        return new_test_user(
            self.env, login=login, groups=groups, company_id=company.id, company_ids=[Command.set(company.ids)])
