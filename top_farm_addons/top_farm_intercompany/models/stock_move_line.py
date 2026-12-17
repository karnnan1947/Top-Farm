from odoo import api, models

LOCKED_FIELDS = {'quantity', 'product_id', 'lot_id', 'location_id', 'location_dest_id', 'owner_id'}


class StockMoveLine(models.Model):
    _inherit = 'stock.move.line'

    @api.model_create_multi
    def create(self, vals_list):
        self.env['stock.move'].browse(
            {vals['move_id'] for vals in vals_list if vals.get('move_id')})._ic_check_not_done()
        return super().create(vals_list)

    def write(self, vals):
        # Odoo lets a done quantity be corrected, which would move the stock but not the posted entries
        if LOCKED_FIELDS & vals.keys():
            self.move_id._ic_check_not_done()
        return super().write(vals)
