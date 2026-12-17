from odoo import api, fields, models, _
from odoo.exceptions import UserError


class StockLocation(models.Model):
    _inherit = 'stock.location'

    ic_unit_id = fields.Many2one(
        'account.analytic.account', string='Business Unit',
        domain="[('root_plan_id.ic_is_business_unit', '=', True)]",
        help="Only needed when this location belongs to another business unit than its warehouse.")
    ic_effective_unit_id = fields.Many2one(
        'account.analytic.account', string='Effective Business Unit',
        compute='_compute_ic_effective_unit_id', store=True, recursive=True, index='btree_not_null')

    @api.depends('ic_unit_id', 'location_id.ic_effective_unit_id', 'warehouse_id.ic_unit_id')
    def _compute_ic_effective_unit_id(self):
        for location in self:
            location.ic_effective_unit_id = (
                location.ic_unit_id
                or location.location_id.ic_effective_unit_id
                or location.warehouse_id.ic_unit_id)

    def write(self, vals):
        if 'ic_unit_id' in vals:
            changed = self.filtered(lambda location: location.ic_unit_id.id != vals['ic_unit_id'])
            changed._ic_check_unit_can_change()
        return super().write(vals)

    def _ic_is_stock(self):
        """Stock owned by a company, as opposed to virtual locations and the company-less transit."""
        self.ensure_one()
        return self.usage in ('internal', 'transit') and bool(self.company_id)

    def _ic_check_unit_can_change(self):
        """The internal margin is tracked per business unit: stock that carries one cannot silently move to
        another unit by relabelling its location."""
        if not self:
            return
        children = self.sudo().with_context(active_test=False).search([('id', 'child_of', self.ids)])
        units = children.ic_effective_unit_id
        if not units:
            return
        balances = self.env['ic.mgmt.cost.ledger'].sudo()._read_group(
            [('held_in', '=', 'stock'), ('unit_id', 'in', units.ids), ('company_id', 'in', children.company_id.ids)],
            ['company_id', 'unit_id', 'product_id'], ['margin_delta:sum'])
        for company, unit, product, margin in balances:
            if not company.currency_id.is_zero(margin):
                raise UserError(_(
                    "The stock of %(product)s in %(unit)s still carries an internal margin, so the business unit of "
                    "this location cannot change. Move the stock to a location of the other unit instead.",
                    product=product.display_name, unit=unit.display_name))
