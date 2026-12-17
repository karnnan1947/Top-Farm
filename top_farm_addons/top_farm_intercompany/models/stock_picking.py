from odoo import fields, models, _
from odoo.exceptions import UserError, ValidationError

from .stock_move import IC_ROLES


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    ic_transfer_id = fields.Many2one(
        'ic.stock.transfer', string='Inter-Company Transfer', copy=False, readonly=True, index='btree_not_null')
    ic_role = fields.Selection(IC_ROLES, string='Inter-Company Role', copy=False, readonly=True)

    def _ic_takes_from_transit(self):
        return self.filtered(lambda picking: picking.ic_role in ('receipt', 'transit_return'))

    def button_validate(self):
        dropped = self._ic_takes_from_transit() & self.browse(self.env.context.get('picking_ids_not_to_backorder') or [])
        if dropped:
            raise UserError(_(
                "The goods not received on %s would stay in transit forever. Keep the backorder, then return them to "
                "the source or write them off from the transfer.", ", ".join(dropped.mapped('name'))))
        return super().button_validate()

    def _check_backorder(self):
        # A partial receipt always leaves a backorder: there is nothing to ask
        return super()._check_backorder() - self._ic_takes_from_transit()

    def _create_backorder_picking(self):
        backorder = super()._create_backorder_picking()
        if self.ic_transfer_id:
            backorder.write({'ic_transfer_id': self.ic_transfer_id.id, 'ic_role': self.ic_role})
        return backorder

    def _create_return(self):
        if self.ic_transfer_id:
            raise UserError(_(
                "Return these goods from the inter-company transfer %s, so that both companies and the transfer "
                "price are reversed together.", self.sudo().ic_transfer_id.name))
        return super()._create_return()

    def _action_done(self):
        ic_pickings = self.filtered('ic_transfer_id')
        if not ic_pickings:
            return super()._action_done()
        if others := self - ic_pickings:
            super(StockPicking, others)._action_done()
        for picking in ic_pickings:
            if picking.move_ids.filtered(lambda m: m.state != 'cancel' and m.quantity and not m.ic_role):
                raise ValidationError(_(
                    "%(picking)s contains products that are not on the inter-company transfer %(transfer)s.",
                    picking=picking.name, transfer=picking.sudo().ic_transfer_id.name))
            # Accounts, journal and costs are read from the active company, which need not be the picking's. It must be
            # the only one: after a manual cost change, Odoo averages over the stock of every selected company.
            picking = picking.with_context(allowed_company_ids=picking.company_id.ids)
            if picking.ic_role in ('receipt', 'transit_return'):
                picking = picking.with_context(cancel_backorder=False)
            super(StockPicking, picking)._action_done()
            if picking.ic_role == 'dispatch':
                picking.sudo().ic_transfer_id._create_receipt(picking.sudo())
        ic_pickings.sudo().ic_transfer_id._refresh_state()
        return True

    def action_view_ic_transfer(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'ic.stock.transfer',
            'res_id': self.sudo().ic_transfer_id.id,
            'view_mode': 'form',
        }
