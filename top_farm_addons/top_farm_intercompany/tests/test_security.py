from odoo import Command
from odoo.exceptions import AccessError, UserError
from odoo.tests import Form, tagged

from .common import IntercompanyCommon

USER = 'top_farm_intercompany.group_ic_user'
APPROVER = 'top_farm_intercompany.group_ic_approver'
VIEWER = 'top_farm_intercompany.group_ic_management'


@tagged('post_install', '-at_install')
class TestSecurity(IntercompanyCommon):

    def setUp(self):
        super().setUp()
        self.mill_clerk = self._user('mill_clerk', self.commercial, USER)
        self.mill_manager = self._user('mill_manager', self.commercial, APPROVER)
        self.farm_clerk = self._user('farm_clerk', self.farm, USER)
        self.farm_manager = self._user('farm_manager', self.farm, APPROVER)
        self._buy(self.feed, 1000, 100, self.wh_feed)

    def _as(self, record, user):
        return record.with_env(self.env(user=user, context={'allowed_company_ids': user.company_ids.ids}))

    def _env_of(self, user):
        return self.env(user=user, context={'allowed_company_ids': user.company_ids.ids})

    # --- Pilot 5: each side only sees its own company -------------------------------
    def test_whole_flow_across_the_boundary(self):
        with Form(self._env_of(self.mill_clerk)['ic.stock.transfer']) as form:
            form.route_id = self._as(self.route_feed, self.mill_clerk)
            with form.line_ids.new() as line:
                line.product_id = self._as(self.feed, self.mill_clerk)
                line.qty_requested = 1000
                line.mgmt_unit_price = 110
        transfer = form.record
        self.assertEqual(transfer.sudo().dest_location_id, self.wh_farm.lot_stock_id)
        transfer.action_submit()
        with self.assertRaises(AccessError):
            transfer.action_approve()
        with self.assertRaises(AccessError):
            self._as(transfer, self.farm_manager).action_approve()
        self._as(transfer, self.mill_manager).action_approve()
        self.assertEqual(transfer.sudo().approved_by_id, self.mill_manager)

        self._ship(transfer)
        self.assertEqual(transfer.state, 'in_transit')
        receipt = transfer.sudo().picking_ids.filtered(lambda p: p.ic_role == 'receipt')
        self.assertFalse(self._env_of(self.mill_clerk)['stock.picking'].search([('id', '=', receipt.id)]))
        with self.assertRaises(AccessError):
            self._as(receipt, self.mill_clerk).button_validate()

        self._validate(self._as(receipt, self.farm_clerk))
        self.assertEqual(transfer.state, 'done')
        self.assertEqual(self._balance(self.transit_account), 0)

        # Nothing else of the farm is visible from the mill
        env = self._env_of(self.mill_clerk)
        self.assertFalse(env['stock.quant'].search([('location_id', '=', self.wh_farm.lot_stock_id.id)]))
        self.assertFalse(env['stock.warehouse'].search([('company_id', '=', self.farm.id)]))
        self.assertFalse(env['stock.move'].search([('company_id', '=', self.farm.id)]))

    def test_form_opens_for_both_sides(self):
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        for user in (self.mill_clerk, self.farm_clerk, self.mill_manager, self.farm_manager):
            record = self._as(transfer, user)
            record.invalidate_recordset()
            with Form(record) as form:
                self.assertEqual(form.state, 'in_transit')
            data = record.web_read({
                'source_warehouse_id': {'fields': {'display_name': {}}},
                'dest_location_id': {'fields': {'display_name': {}}}})[0]
            self.assertIn("Feed Mill", data['source_warehouse_id']['display_name'])
            self.assertTrue(data['dest_location_id']['display_name'])

    def test_other_transfers_are_hidden(self):
        outsider = self._user('outsider', self.env['res.company'].create({'name': "Outsider"}), APPROVER)
        transfer = self._transfer(1000, 110)
        env = self._env_of(outsider)
        self.assertFalse(env['ic.stock.transfer'].search([('id', '=', transfer.id)]))
        self.assertFalse(env['ic.stock.transfer.line'].search([('id', '=', transfer.line_ids.id)]))
        self.assertFalse(env['ic.transfer.route'].search([('id', '=', self.route_feed.id)]))

    # --- The approval cannot be bypassed ------------------------------------------------
    def test_no_approval_by_writing_fields(self):
        env = self._env_of(self.mill_clerk)
        transfer = env['ic.stock.transfer'].create({
            'route_id': self.route_feed.id, 'state': 'approved', 'approved_by_id': self.mill_manager.id,
            'line_ids': [Command.create({'product_id': self.feed.id, 'qty_requested': 10, 'mgmt_unit_price': 110})]})
        self.assertEqual((transfer.state, transfer.approved_by_id), ('draft', env['res.users']))
        for vals in ({'state': 'approved'}, {'approved_by_id': self.mill_manager.id}, {'is_return': True}):
            with self.assertRaises(AccessError):
                transfer.write(vals)
        transfer.action_submit()
        with self.assertRaises(UserError):
            transfer.line_ids.qty_requested = 5000
        with self.assertRaises(AccessError):
            transfer.line_ids.mgmt_unit_price = 1
        with self.assertRaises(UserError):
            transfer.line_ids = [Command.create({'product_id': self.maize.id})]
        with self.assertRaises(UserError):
            transfer.unlink()
        # The approver may correct the price, until it is approved
        approver = self._as(transfer, self.mill_manager)
        approver.line_ids.mgmt_unit_price = 112
        approver.action_approve()
        with self.assertRaises(UserError):
            approver.line_ids.mgmt_unit_price = 150
        self.assertEqual(transfer.line_ids.mgmt_unit_price, 112)

    def test_write_off_needs_an_approver(self):
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        clerk = self._as(transfer, self.farm_clerk)
        wizard = self._env_of(self.farm_clerk)['ic.return.wizard'].browse(clerk.action_write_off()['res_id'])
        wizard.write({'reason': "Lost", 'loss_side': 'dest'})
        wizard.line_ids.quantity = 10
        with self.assertRaises(AccessError):
            wizard.action_confirm()
        # An approver of the farm cannot charge the loss to the mill
        manager = self._env_of(self.farm_manager)['ic.return.wizard'].browse(
            self._as(transfer, self.farm_manager).action_write_off()['res_id'])
        manager.write({'reason': "Lost", 'loss_side': 'source'})
        manager.line_ids.quantity = 10
        with self.assertRaises(AccessError):
            manager.action_confirm()
        manager.loss_side = 'dest'
        manager.action_confirm()
        self.assertEqual(self._balance(self.loss_account, self.farm), 1000)

    # --- Margins are for approvers and management -----------------------------------------
    def test_margin_visibility(self):
        transfer = self._transfer(1000, 110)
        self._ship(transfer)
        self.assertEqual(self._as(transfer, self.mill_manager).total_internal_margin, 10000)
        with self.assertRaises(AccessError):
            self._as(transfer, self.mill_clerk).read(['total_internal_margin'])
        with self.assertRaises(AccessError):
            self._env_of(self.mill_clerk)['ic.mgmt.cost.ledger'].search([])
        with self.assertRaises(AccessError):
            self._env_of(self.mill_clerk)['ic.mgmt.pnl.report'].search([])

        self._receive(transfer)
        viewer = self._user('farm_viewer', self.farm, VIEWER)
        self.env.flush_all()
        for model in ('ic.mgmt.cost.ledger', 'ic.mgmt.pnl.report'):
            rows = self._env_of(viewer)[model].search([])
            self.assertFalse(rows.company_id - self.farm, f"{model} leaks the other company")
        rows = self._env_of(viewer)['ic.mgmt.cost.ledger'].search([])
        self.assertTrue(rows)
        with self.assertRaises(AccessError):
            rows.unlink()
        with self.assertRaises(AccessError):
            rows[0].write({'margin_delta': 0})
