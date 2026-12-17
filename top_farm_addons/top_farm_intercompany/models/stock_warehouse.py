from odoo import fields, models


class StockWarehouse(models.Model):
    _inherit = 'stock.warehouse'

    ic_unit_id = fields.Many2one(
        'account.analytic.account', string='Business Unit',
        domain="[('root_plan_id.ic_is_business_unit', '=', True)]",
        help="Business unit the stock of this warehouse belongs to in the management reports.")

    def write(self, vals):
        if 'ic_unit_id' in vals:
            changed = self.filtered(lambda warehouse: warehouse.ic_unit_id.id != vals['ic_unit_id'])
            changed.view_location_id._ic_check_unit_can_change()
        return super().write(vals)
