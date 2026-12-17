from odoo import api, fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    ic_transit_account_id = fields.Many2one(
        'account.account', string='Inter-Company Stock Transit Account',
        domain="[('account_type', '=', 'asset_current')]",
        help="Current asset account, shared by every company that takes part in the transfers.")
    ic_transit_loss_account_id = fields.Many2one(
        related='company_id.ic_transit_loss_account_id', readonly=False)

    @api.model
    def get_values(self):
        values = super().get_values()
        transit = self.env.ref('stock.stock_location_inter_company', raise_if_not_found=False)
        values['ic_transit_account_id'] = transit.sudo().valuation_account_id.id if transit else False
        return values

    def set_values(self):
        super().set_values()
        transit = self.env.ref('stock.stock_location_inter_company').sudo()
        if transit.valuation_account_id != self.ic_transit_account_id:
            transit.valuation_account_id = self.ic_transit_account_id
        if self.ic_transit_account_id and not transit.active:
            transit.active = True
